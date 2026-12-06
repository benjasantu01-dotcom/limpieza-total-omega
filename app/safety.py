"""
safety.py — capa de seguridad para la manipulación de archivos.

Este módulo provee funciones de validación estricta para prevenir modificaciones
accidentales o maliciosas en directorios del sistema o archivos críticos.
Todo cambio destructivo debe pasar obligatoriamente por `ensure_safe_to_modify`.

El diseño sigue un enfoque defensivo:
1. Las rutas son normalizadas y resueltas antes de cualquier inspección.
2. Se utilizan identificadores de archivo (File ID) en lugar de nombres de ruta 
   para mitigar condiciones de carrera (Time-of-Check Time-of-Use).
3. Las operaciones de E/S nativas se encapsulan para manejar excepciones de 
   Windows que no mapean directamente a `OSError`.
"""

from __future__ import annotations
import os
import stat
import re
import ctypes
import time
import errno
import sys
from enum import Enum, auto, IntEnum
from pathlib import Path
from typing import Union, Iterable, TypeAlias, Final, NamedTuple, Callable, Optional, TypedDict, Any, Dict, List
from functools import lru_cache
import unicodedata

# Constantes de error de Win32 API para llamadas nativas
ERROR_SHARING_VIOLATION: Final[int] = 32
ERROR_FILE_NOT_FOUND: Final[int] = 2
ERROR_ACCESS_DENIED: Final[int] = 5
ERROR_INSUFFICIENT_BUFFER: Final[int] = 122
ERROR_INVALID_NAME: Final[int] = 123
ERROR_DEVICE_NOT_AVAILABLE: Final[int] = 55
ERROR_NETWORK_UNREACHABLE: Final[int] = 1231
ERROR_WRITE_PROTECT: Final[int] = 19
INVALID_FILE_ATTRIBUTES: Final[int] = 0xFFFFFFFF
INVALID_HANDLE_VALUE: Final[int] = -1
LONG_PATH_PREFIX: Final[str] = "\\\\?\\"
FILE_ID_INFO_LEVEL: Final[int] = 18
FILE_FLAG_BACKUP_SEMANTICS: Final[int] = 0x02000000
FILE_SHARE_READ: Final[int] = 0x00000001
FILE_SHARE_WRITE: Final[int] = 0x00000002
FILE_SHARE_DELETE: Final[int] = 0x00000004
LOCKFILE_EXCLUSIVE_LOCK: Final[int] = 0x00000002
GetFileExInfoStandard: Final[int] = 0
GLOBALROOT_SHADOW_PREFIX: Final[str] = "\\GLOBALROOT\\DEVICE\\HARDDISKVOLUMESHADOWCOPY"
IO_REPARSE_TAG_MOUNT_POINT: Final[int] = 0xA0000003
IO_REPARSE_TAG_SYMLINK: Final[int] = 0xA000000C
IO_REPARSE_TAG_HSM: Final[int] = 0xC0000004
FSCTL_GET_REPARSE_POINT: Final[int] = 0x000900A8

PathLike: TypeAlias = Union[str, os.PathLike]
ViolationPredicate: TypeAlias = Callable[[Path, os.stat_result, "SecurityDescriptor"], bool]
ValidatorMap: TypeAlias = Dict["ProtectionReason", ViolationPredicate]

# Caché con política LRU para prevenir fugas de memoria
_CACHE_SIZE_LIMIT: Final[int] = 1024
_CACHE: Dict[str, tuple[Any, float]] = {}
_FILE_ID_CACHE: Dict[str, tuple[int, int, int, int]] = {}

def _get_from_cache(key: str) -> Any:
    """
    Recupera un valor del caché interno si la entrada existe y el TTL (2s) es válido.
    Minimiza el overhead de I/O en validaciones repetitivas sobre la misma ruta.
    """
    val = _CACHE.get(key)
    if val and (time.monotonic() - val[1] < 2.0):
        return val[0]
    return None

def _set_cache(key: str, value: Any) -> None:
    """
    Almacena un valor aplicando una política de expiración y limpieza LRU simple.
    Evita que el mapa de seguridad crezca ilimitadamente durante escaneos masivos.
    """
    if len(_CACHE) >= _CACHE_SIZE_LIMIT:
        try:
            oldest = min(_CACHE, key=lambda k: _CACHE[k][1])
            del _CACHE[oldest]
        except (ValueError, KeyError):
            pass
    _CACHE[key] = (value, time.monotonic())

_KERNEL_PROTECTED_FILES: Final[frozenset[str]] = frozenset((
    "pagefile.sys", "hiberfil.sys", "swapfile.sys", "dumpstack.log.tmp", 
    "memory.dmp", "bootmgr", "ntldr", "ntdetect.com"
))
_SYSTEM_CRITICAL_DIRS: Final[tuple[str, ...]] = (
    "windows", "system32", "syswow64", "config", "drivers"
)

_BIDI_CONTROL_PATTERN: Final[re.Pattern] = re.compile(
    r'[\u200E\u200F\u202A-\u202E\u206A-\u206F\u0000-\u001F]'
)

@lru_cache(maxsize=1)
def _get_app_managed_prefixes() -> tuple[str, ...]:
    """Retorna las rutas base del perfil de usuario donde reside la app para exclusión de seguridad."""
    prefixes = set()
    for env_var in ("LOCALAPPDATA", "APPDATA"):
        val = os.environ.get(env_var)
        if val:
            prefixes.add(val.lower() + os.sep)
    return tuple(prefixes)

class _SafetyConstraint(NamedTuple):
    condition: bool
    error_msg: str
    error_code: SafetyValidationErrorCode

class PathValidationResult(NamedTuple):
    is_valid: bool
    error: Optional[UnsafePathError] = None

class PathContext(NamedTuple):
    path: Path
    path_str: str
    guard: SafetyGuard

class VolumeViolation(NamedTuple):
    condition: bool
    error_msg: str
    code: SafetyValidationErrorCode

class HighLevelRule(NamedTuple):
    condition: bool
    msg: str
    code: SafetyValidationErrorCode

def _validate_kernel_handles(handle: int) -> None:
    """
    Cierra de forma segura un handle del kernel de Windows.
    Wrapper para manejar excepciones de tipo y validaciones de valor inválido.
    """
    if handle is not None and handle != INVALID_HANDLE_VALUE:
        try:
            ctypes.windll.kernel32.CloseHandle(handle)
        except (AttributeError, OSError):
            pass

class SafetyValidationCategory(Enum):
    """Clasificación lógica de los errores para categorizar el impacto en el sistema."""
    STRUCTURE = auto()   
    INTEGRITY = auto()   
    PERMISSION = auto()  
    ENVIRONMENT = auto() 

class SafetyValidationErrorCode(IntEnum):
    """
    Lista exhaustiva de códigos de error para identificar la falla específica.
    Permite una gestión de excepciones más granular fuera de este módulo.
    """
    GENERIC = 0
    NULL_CHAR = 1
    INVALID_CHARS = 2
    RESERVED_NAME = 3
    UNC_PATH = 4
    PATH_TOO_LONG = 5
    OUT_OF_BOUNDS = 6
    ROOT_ACCESS = 7
    PROTECTED_SYSTEM_PATH = 8
    REPARSE_POINT_DETECTED = 9
    FILE_IN_USE = 10
    SENSITIVE_EXTENSIONS = 11
    HARD_LINK_DETECTED = 12
    ACCESS_DENIED = 13
    IO_ERROR = 14
    RELATIVE_PATH_NOT_ALLOWED = 15
    SUSPICIOUS_ENCODING = 16
    ADS_DETECTED = 17
    OFFLINE_FILE = 18
    ENCRYPTED_OR_COMPRESSED = 19
    VOLUME_READ_ONLY = 20
    REMOVABLE_DRIVE_DETECTED = 22
    KERNEL_LOCKED_FILE = 23
    WRITE_ACCESS_DENIED = 24
    MOUNT_POINT_DETECTED = 25
    TOCTOU_VIOLATION = 26
    SPARSE_FILE_DETECTED = 27
    DEVICE_FILE_DETECTED = 28
    EMPTY_FILE = 29
    VOLUME_RESTRICTED = 30
    PATH_TOO_DEEP = 31
    SYSTEM_OWNER_PROTECTION = 32
    VIRTUAL_DRIVE_DETECTED = 33
    CIRCULAR_REFERENCE = 35
    ADMIN_PRIVILEGE_VIOLATION = 36
    VOLUME_SHADOW_COPY = 38
    FILENAME_TOO_LONG = 39
    INVALID_PATH_TYPE = 40
    APP_DIRECTORY_VIOLATION = 41
    FILE_TOO_LARGE = 42
    USER_PROFILE_PROTECTION = 43

class SafetyGuard:
    """
    Clase contenedora de una ruta para verificar su estado de seguridad actual.
    Utiliza caché interno para no re-ejecutar verificaciones costosas de descriptores.
    """
    def __init__(self, target_path: Path):
        if not target_path:
            raise UnsafePathError("Ruta nula en SafetyGuard.", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.STRUCTURE)
        self.path = target_path
        self.path_str = str(target_path)
        self.is_nt = os.name == 'nt'
        self._descriptor_cache: Optional[SecurityDescriptor] = None

    def is_locked(self) -> bool:
        """Determina si un archivo está bloqueado por el S.O. o un proceso externo."""
        if not self.is_nt or not self.path_str: 
            return False
        try:
            return not _is_file_accessible(self.path_str, require_write=True) or _is_file_in_use_by_system(self.path_str)
        except (OSError, AttributeError, TypeError):
            return True

    def get_descriptor(self) -> SecurityDescriptor:
        """Obtiene una estructura de datos inmutable que representa los permisos y metadatos críticos."""
        if self._descriptor_cache is None:
            try:
                self._descriptor_cache = SecurityDescriptor.from_path(self.path_str)
            except Exception:
                # Default to restrictive safe state if audit fails
                self._descriptor_cache = SecurityDescriptor(0, True, True, True, True)
        return self._descriptor_cache

class REPARSE_DATA_BUFFER(ctypes.Structure):
    _fields_ = [("ReparseTag", ctypes.c_ulong), ("ReparseDataLength", ctypes.c_ushort), ("Reserved", ctypes.c_ushort)]

def _is_reparse_point(path_str: str) -> bool:
    """
    Detecta puntos de reparseo (junctions, enlaces simbólicos NTFS).
    Utiliza DeviceIoControl para consultar directamente al driver del filesystem.
    """
    if os.name != 'nt' or not path_str: return False
    attrs = ctypes.windll.kernel32.GetFileAttributesW(_to_long_path(path_str))
    if attrs == INVALID_FILE_ATTRIBUTES or not (attrs & 0x400): return False
    
    handle = ctypes.windll.kernel32.CreateFileW(
        _to_long_path(path_str), 0, FILE_SHARE_READ|FILE_SHARE_WRITE|FILE_SHARE_DELETE,
        None, 3, FILE_FLAG_BACKUP_SEMANTICS, None
    )
    if handle == INVALID_HANDLE_VALUE: return False
    try:
        rdb = REPARSE_DATA_BUFFER()
        returned = ctypes.c_ulong()
        return bool(ctypes.windll.kernel32.DeviceIoControl(
            handle, FSCTL_GET_REPARSE_POINT, None, 0, ctypes.byref(rdb), 8, ctypes.byref(returned), None
        ))
    finally:
        _validate_kernel_handles(handle)

def _is_file_accessible_robust(path_str: str) -> bool:
    """Comprobación básica de existencia y accesibilidad manejando errores de Windows."""
    if os.name != 'nt': return True
    try:
        attrs = ctypes.windll.kernel32.GetFileAttributesW(_to_long_path(path_str))
        if attrs == INVALID_FILE_ATTRIBUTES:
            err = ctypes.windll.kernel32.GetLastError()
            return err not in (ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION, ERROR_WRITE_PROTECT)
        return True
    except Exception:
        return False

def _is_file_accessible_with_retry(path_str: str, require_write: bool = False, retries: int = 2) -> bool:
    """Verificación de acceso con estrategia de reintento para bloqueos transitorios."""
    for i in range(retries + 1):
        if _is_file_accessible(path_str, require_write):
            return True
        if i < retries:
            time.sleep(0.05 * (2 ** i))
    return False

@lru_cache(maxsize=1024)
def _is_file_accessible(path_str: str, require_write: bool = False) -> bool:
    """
    Verifica si el subsistema de E/S permite interactuar con la ruta.
    Utiliza un intento de apertura con bloqueo de escritura exclusivo para asegurar exclusividad.
    """
    if os.name != 'nt' or not path_str or _has_invalid_chars(path_str) or _is_device_path(path_str): 
        return True
    
    if os.path.basename(path_str).lower() in _KERNEL_PROTECTED_FILES:
        return False

    kernel32 = ctypes.windll.kernel32
    long_path = _to_long_path(path_str)
    
    try:
        attrs = kernel32.GetFileAttributesW(long_path)
        if attrs == INVALID_FILE_ATTRIBUTES:
            if kernel32.GetLastError() in (ERROR_SHARING_VIOLATION, ERROR_WRITE_PROTECT):
                return False
                
        share_mode = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
        old_error_mode = kernel32.SetErrorMode(0x0001 | 0x8000)
        handle = kernel32.CreateFileW(
            long_path, 
            0x40000000 if require_write else 0,
            share_mode,
            None, 
            3,
            FILE_FLAG_BACKUP_SEMANTICS, 
            None
        )
        
        try:
            if handle != INVALID_HANDLE_VALUE:
                ol = ctypes.c_ulong(0)
                if not kernel32.LockFileEx(handle, LOCKFILE_EXCLUSIVE_LOCK, 0, 1, 0, ctypes.byref(ctypes.c_void_p(0))):
                    return False
                kernel32.UnlockFile(handle, 0, 0, 1, 0)
                
                buf = ctypes.create_unicode_buffer(1024)
                if kernel32.GetFinalPathNameByHandleW(handle, buf, 1024, 0) > 0:
                    final_path = Path(buf.value)
                    if _is_system_directory_junction(path_str):
                        return False
                    if final_path.anchor != Path(path_str).anchor and not _is_unc_path(path_str):
                        return False
                return True
            return kernel32.GetLastError() not in (ERROR_SHARING_VIOLATION, ERROR_ACCESS_DENIED, ERROR_WRITE_PROTECT)
        finally:
            _validate_kernel_handles(handle)
            kernel32.SetErrorMode(old_error_mode)
    except (OSError, ctypes.ArgumentError, AttributeError, TypeError):
        return False

class FILE_ID_128(ctypes.Structure):
    _fields_ = [("Identifier", ctypes.c_ubyte * 16)]

class FILE_ID_INFO(ctypes.Structure):
    _fields_ = [
        ("VolumeSerialNumber", ctypes.c_uint64),
        ("FileId", FILE_ID_128),
    ]

class WIN32_FILE_ATTRIBUTE_DATA(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", ctypes.c_uint32),
        ("ftCreationTime", ctypes.c_uint64),
        ("ftLastAccessTime", ctypes.c_uint64),
        ("ftLastWriteTime", ctypes.c_uint64),
        ("nFileSizeHigh", ctypes.c_uint32),
        ("nFileSizeLow", ctypes.c_uint32),
    ]

class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", ctypes.c_uint32),
        ("ftCreationTime", ctypes.c_uint64),
        ("ftLastAccessTime", ctypes.c_uint64),
        ("ftLastWriteTime", ctypes.c_uint64),
        ("dwVolumeSerialNumber", ctypes.c_uint32),
        ("nFileSizeHigh", ctypes.c_uint32),
        ("nFileSizeLow", ctypes.c_uint32),
        ("nNumberOfLinks", ctypes.c_uint32),
        ("nFileIndexHigh", ctypes.c_uint32),
        ("nFileIndexLow", ctypes.c_uint32),
    ]

class SafetyState(NamedTuple):
    path: Path
    descriptor: SecurityDescriptor
    stat_result: os.stat_result
    file_id: tuple[int, int, int, int]

@lru_cache(maxsize=128)
def _get_volume_serial(root_path: str) -> int:
    """Extrae el número de serie único de un volumen para evitar ambigüedades en rutas."""
    if os.name != 'nt' or not root_path: return 0
    
    serial = ctypes.c_ulong(0)
    kernel32 = ctypes.windll.kernel32
    old_error_mode = kernel32.SetErrorMode(0x0001 | 0x8000)
    try:
        if kernel32.GetVolumeInformationW(root_path, None, 0, ctypes.byref(serial), None, None, None, 0):
            return serial.value
    except (ctypes.ArgumentError, TypeError):
        pass
    finally:
        kernel32.SetErrorMode(old_error_mode)
    return 0

def _get_file_id(path_str: str) -> tuple[int, int, int, int]:
    """Genera un identificador único (Volumen + Índice) inmutable para un archivo con caché de sesión."""
    if not isinstance(path_str, str) or not path_str:
        return (0, 0, 0, 0)
    
    if path_str in _FILE_ID_CACHE:
        return _FILE_ID_CACHE[path_str]
    
    res = (0, 0, 0, 0)
    if os.name == 'nt':
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateFileW(_to_long_path(path_str), 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, None, 3, FILE_FLAG_BACKUP_SEMANTICS, None)
        try:
            if handle != INVALID_HANDLE_VALUE:
                info = BY_HANDLE_FILE_INFORMATION()
                if kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
                    res = (info.dwVolumeSerialNumber, info.nFileIndexHigh, info.nFileIndexLow, 0)
        finally:
            _validate_kernel_handles(handle)
    else:
        try:
            st = os.stat(path_str)
            res = (st.st_dev, st.st_ino, 0, 0)
        except (OSError, AttributeError, ValueError):
            pass
                
    _FILE_ID_CACHE[path_str] = res
    return res

def _validate_consistent_file_identity(path: Path, expected_id: tuple[int, int, int, int]) -> None:
    """
    Compara la identidad actual del archivo contra una previamente capturada.
    
    POR QUÉ: Previene ataques TOCTOU (Time-of-Check Time-of-Use), donde un archivo 
    legítimo es reemplazado por un enlace simbólico o un archivo de sistema 
    entre la validación y la escritura.
    """
    if os.name != 'nt' or expected_id == (0, 0, 0, 0) or _has_invalid_chars(str(path)): return
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateFileW(_to_long_path(str(path)), 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, None, 3, FILE_FLAG_BACKUP_SEMANTICS, None)
    if handle == INVALID_HANDLE_VALUE: return
    try:
        info = BY_HANDLE_FILE_INFORMATION()
        if kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            current_id = (info.dwVolumeSerialNumber, info.nFileIndexHigh, info.nFileIndexLow, 0)
            if (expected_id[0], expected_id[1], expected_id[2], 0) != current_id:
                raise UnsafePathError("Identidad de archivo cambiada (TOCTOU).", SafetyValidationErrorCode.TOCTOU_VIOLATION, SafetyValidationCategory.INTEGRITY)
    finally:
        _validate_kernel_handles(handle)

class SafetyAction(Enum):
    READ = auto()
    MODIFY = auto()

class Win32Attr(IntEnum):
    """Flags de atributos definidos por la API nativa de Windows."""
    READONLY: int = 0x01
    HIDDEN: int = 0x02
    SYSTEM: int = 0x04
    DIRECTORY: int = 0x10
    TEMPORARY: int = 0x100
    SPARSE_FILE: int = 0x200
    REPARSE_POINT: int = 0x400
    COMPRESSED: int = 0x800
    OFFLINE: int = 0x1000
    ENCRYPTED: int = 0x4000

class SecurityDescriptor(NamedTuple):
    """Objeto inmutable que resume las propiedades de seguridad de un archivo."""
    attrs: int
    is_protected_system: bool
    is_in_use: bool
    is_readonly: bool
    is_reparse: bool
    
    def has_flag(self, flag: Win32Attr) -> bool:
        """Verifica si un atributo específico está activado."""
        return bool(self.attrs & flag)

    @classmethod
    def from_path(cls, path_str: str) -> SecurityDescriptor:
        """
        Constructor de factoría que audita un archivo para construir su perfil de seguridad.
        
        QUÉ: Realiza consultas de atributos de nivel kernel y heurísticas sobre el uso.
        POR QUÉ: Centraliza la lógica de "qué hace a un archivo peligroso o protegido".
        """
        if not isinstance(path_str, str) or not path_str or _has_invalid_chars(path_str):
            return cls(0, True, True, True, True)
        try:
            clean_path = path_str.rstrip(' .')
            attrs = _get_file_attrs(clean_path)
            if attrs == INVALID_FILE_ATTRIBUTES:
                return cls(0, True, True, True, True)
                
            is_reparse = bool(attrs & Win32Attr.REPARSE_POINT) or _is_reparse_point(clean_path)
            risk_flags = (Win32Attr.HIDDEN | Win32Attr.SYSTEM | Win32Attr.OFFLINE | 
                          Win32Attr.TEMPORARY | Win32Attr.REPARSE_POINT)
            is_protected = bool(attrs & risk_flags) or is_reparse or _is_file_owned_by_system(clean_path)
            is_in_use = is_protected or not _is_file_accessible_with_retry(clean_path)
            
            return cls(
                attrs=attrs,
                is_protected_system=is_protected,
                is_in_use=is_in_use,
                is_readonly=bool(attrs & Win32Attr.READONLY),
                is_reparse=is_reparse
            )
        except Exception:
            return cls(0, True, True, True, True)

class FileMetadata(TypedDict):
    is_reparse: bool
    is_system_hidden: bool
    is_readonly: bool
    is_in_use: bool

__all__ = [
    "UnsafePathError", "PROTECTED_DIR_NAMES", "SENSITIVE_EXTENSIONS", "normalize",
    "is_drive_root", "is_protected_path", "is_within_directory", "ensure_safe_to_modify",
    "is_safe_to_modify", "filter_safe_paths", "is_sensitive_file", "describe_protection",
    "is_running_as_admin",
]

MAX_PATH_LENGTH: Final[int] = 260
MAX_FILENAME_LENGTH: Final[int] = 255
MAX_FILE_SIZE: Final[int] = 2 * 1024 * 1024 * 1024
MAX_DIRECTORY_DEPTH: Final[int] = 32
MAX_REPARSE_DEPTH: Final[int] = 4
DRIVE_UNKNOWN: Final[int] = 0
DRIVE_NO_ROOT_DIR: Final[int] = 1
DRIVE_REMOVABLE: Final[int] = 2 
DRIVE_FIXED: Final[int] = 3     
DRIVE_REMOTE: Final[int] = 4    
DRIVE_CDROM: Final[int] = 5     
DRIVE_RAMDISK: Final[int] = 6   

@lru_cache(maxsize=512)
def _to_long_path(path_str: str) -> str:
    """Convierte rutas a formato UNC (`\\?\`) para evadir el límite MAX_PATH."""
    if not isinstance(path_str, str) or not path_str or _has_invalid_chars(path_str):
        return ""
    if os.name == 'nt':
        if path_str.startswith(LONG_PATH_PREFIX):
            return path_str
        if path_str.startswith("\\\\"):
            return "\\\\?\\UNC" + path_str[1:] if not path_str.startswith("\\\\?\\") else path_str
        try:
            p_obj = Path(path_str)
            return LONG_PATH_PREFIX + os.fspath(p_obj.absolute())
        except (OSError, AttributeError, TypeError):
            return path_str
    return path_str

def _is_path_too_long(path_str: str) -> bool:
    """Comprueba si una ruta excede el límite estándar de Windows."""
    return isinstance(path_str, str) and len(path_str) > MAX_PATH_LENGTH

@lru_cache(maxsize=1024)
def _get_file_attrs(path_str: str) -> int:
    """Wrapper para obtener atributos nativos de archivo."""
    if not isinstance(path_str, str) or not path_str or _has_invalid_chars(path_str):
        return 0
    
    try:
        long_p = _to_long_path(path_str)
        if not long_p: return 0
        attrs = ctypes.windll.kernel32.GetFileAttributesW(long_p)
        if attrs == INVALID_FILE_ATTRIBUTES:
            error = ctypes.windll.kernel32.GetLastError()
            if error == ERROR_ACCESS_DENIED:
                attrs = Win32Attr.SYSTEM
            else:
                return INVALID_FILE_ATTRIBUTES
        return attrs
    except (OSError, ctypes.ArgumentError, AttributeError, TypeError, Exception):
        return 0

class UnsafePathError(Exception):
    """Excepción lanzada cuando una operación viola las reglas de seguridad."""
    def __init__(self, message: str, code: SafetyValidationErrorCode = SafetyValidationErrorCode.GENERIC, category: SafetyValidationCategory = SafetyValidationCategory.STRUCTURE):
        super().__init__(f"[{category.name}] [{code.name}] {message}")
        self.code = code
        self.category = category

class ProtectionReason(Enum):
    """Razones técnicas por las cuales una ruta es considerada insegura."""
    INACCESSIBLE = auto()
    REPARSE_POINT = auto()
    READ_ONLY = auto()
    IN_USE = auto()
    SYSTEM_HIDDEN = auto()
    HARD_LINK = auto()
    SYMLINK = auto()
    ADS = auto()
    EMPTY_FILE = auto()
    EXCESSIVE_DEPTH = auto()
    MOUNT_POINT = auto()
    EXCESSIVE_SIZE = auto()
    INVALID_TYPE = auto()
    OFFLINE = auto()
    ENCRYPTED_OR_COMPRESSED = auto()
    VOLUME_READ_ONLY = auto()
    REMOTE_DRIVE = auto()
    REMOVABLE_DRIVE = auto()
    KERNEL_LOCKED = auto()
    ACCESS_WRITE = auto()
    TOCTOU_VIOLATION = auto()
    SPARSE_FILE = auto()
    DEVICE_FILE_DETECTED = auto()
    VOLUME_RESTRICTED = auto()
    SYSTEM_OWNER = auto()
    VIRTUAL_DRIVE = auto()
    CIRCULAR_REF = auto()
    ADMIN_PRIVILEGE = auto()
    SHADOW_COPY = auto()
    INVALID_PATH_TYPE = auto()
    USER_PROFILE = auto()

_VALIDATOR_MAP: ValidatorMap = {
    ProtectionReason.SYMLINK: lambda p, st, sd: p.is_symlink(),
    ProtectionReason.REPARSE_POINT: lambda p, st, sd: sd.is_reparse,
    ProtectionReason.KERNEL_LOCKED: lambda p, st, sd: _is_kernel_managed(str(p)),
    ProtectionReason.READ_ONLY: lambda p, st, sd: not bool(st.st_mode & stat.S_IWRITE) or sd.is_readonly,
    ProtectionReason.VOLUME_READ_ONLY: lambda p, st, sd: _is_volume_readonly(str(p)),
    ProtectionReason.REMOVABLE_DRIVE: lambda p, st, sd: _is_volume_removable_media(str(p)),
    ProtectionReason.VOLUME_RESTRICTED: lambda p, st, sd: _is_volume_compressed_or_encrypted(str(p)),
    ProtectionReason.IN_USE: lambda p, st, sd: sd.is_in_use,
    ProtectionReason.SYSTEM_HIDDEN: lambda p, st, sd: sd.is_protected_system,
    ProtectionReason.OFFLINE: lambda p, st, sd: sd.has_flag(Win32Attr.OFFLINE),
    ProtectionReason.ENCRYPTED_OR_COMPRESSED: lambda p, st, sd: sd.has_flag(Win32Attr.COMPRESSED) or sd.has_flag(Win32Attr.ENCRYPTED),
    ProtectionReason.SPARSE_FILE: lambda p, st, sd: sd.has_flag(Win32Attr.SPARSE_FILE),
    ProtectionReason.HARD_LINK: lambda p, st, sd: p.is_file() and st.st_nlink > 1,
    ProtectionReason.ADS: lambda p, st, sd: _has_alternate_data_stream(p.name),
    ProtectionReason.MOUNT_POINT: lambda p, st, sd: os.path.ismount(p),
    ProtectionReason.INVALID_TYPE: lambda p, st, sd: not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)),
    ProtectionReason.SYSTEM_OWNER: lambda p, st, sd: _is_file_owned_by_system(str(p)),
    ProtectionReason.VIRTUAL_DRIVE: lambda p, st, sd: _is_virtual_drive(str(p)),
    ProtectionReason.SHADOW_COPY: lambda p, st, sd: _is_volume_shadow_copy(str(p)),
    ProtectionReason.INVALID_PATH_TYPE: lambda p, st, sd: bool(sd.attrs & (Win32Attr.OFFLINE)) and not p.is_file(),
    ProtectionReason.USER_PROFILE: lambda p, st, sd: any(str(p).lower().startswith(p_val) for p_val in _get_app_managed_prefixes())
}

_REASON_TO_CODE: Final[dict[ProtectionReason, SafetyValidationErrorCode]] = {
    ProtectionReason.SYMLINK: SafetyValidationErrorCode.REPARSE_POINT_DETECTED,
    ProtectionReason.HARD_LINK: SafetyValidationErrorCode.HARD_LINK_DETECTED,
    ProtectionReason.OFFLINE: SafetyValidationErrorCode.OFFLINE_FILE,
    ProtectionReason.ENCRYPTED_OR_COMPRESSED: SafetyValidationErrorCode.ENCRYPTED_OR_COMPRESSED,
    ProtectionReason.IN_USE: SafetyValidationErrorCode.FILE_IN_USE,
    ProtectionReason.REPARSE_POINT: SafetyValidationErrorCode.REPARSE_POINT_DETECTED,
    ProtectionReason.ADS: SafetyValidationErrorCode.ADS_DETECTED,
    ProtectionReason.VOLUME_READ_ONLY: SafetyValidationErrorCode.VOLUME_READ_ONLY,
    ProtectionReason.REMOVABLE_DRIVE: SafetyValidationErrorCode.REMOVABLE_DRIVE_DETECTED,
    ProtectionReason.VOLUME_RESTRICTED: SafetyValidationErrorCode.VOLUME_RESTRICTED,
    ProtectionReason.KERNEL_LOCKED: SafetyValidationErrorCode.KERNEL_LOCKED_FILE,
    ProtectionReason.ACCESS_WRITE: SafetyValidationErrorCode.WRITE_ACCESS_DENIED,
    ProtectionReason.MOUNT_POINT: SafetyValidationErrorCode.MOUNT_POINT_DETECTED,
    ProtectionReason.SPARSE_FILE: SafetyValidationErrorCode.SPARSE_FILE_DETECTED,
    ProtectionReason.READ_ONLY: SafetyValidationErrorCode.WRITE_ACCESS_DENIED,
    ProtectionReason.SYSTEM_OWNER: SafetyValidationErrorCode.SYSTEM_OWNER_PROTECTION,
    ProtectionReason.VIRTUAL_DRIVE: SafetyValidationErrorCode.VIRTUAL_DRIVE_DETECTED,
    ProtectionReason.SHADOW_COPY: SafetyValidationErrorCode.VOLUME_SHADOW_COPY,
    ProtectionReason.INVALID_PATH_TYPE: SafetyValidationErrorCode.INVALID_PATH_TYPE,
    ProtectionReason.USER_PROFILE: SafetyValidationErrorCode.USER_PROFILE_PROTECTION,
}

class ValidationContext(Enum):
    STRUCTURAL = auto()
    INTEGRITY = auto()

PROTECTED_DIR_NAMES: Final[set[str]] = {
    "windows", "winnt", "system32", "syswow64", "system", "boot",
    "program files", "program files (x86)", "programdata",
    "$recycle.bin", "system volume information", "recovery",
    "perflogs", "msocache", "$windows.~bt", "$windows.~ws",
    "windowsapps", "assembly", "winsxs", "drivers", "drivestore",
    ".ssh", ".gnupg", "microsoft\\crypto", "protect",
    "bin", "sbin", "usr", "etc", "var", "lib", "lib64", "proc", "sys",
    "dev", "root", "library", "applications",
    "config.msi", "installer",
}

SENSITIVE_EXTENSIONS: Final[set[str]] = {
    ".sys", ".dll", ".exe", ".msi", ".drv", ".ocx", ".cpl", ".efi",
    ".reg", ".pol", ".key", ".pem", ".pfx", ".p12", ".crt", ".cer",
}

@lru_cache(maxsize=1)
def _get_system_root_paths() -> tuple[str, ...]:
    """Retorna las rutas fundamentales del sistema operativo."""
    env_keys = ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData")
    paths = set()
    for v in env_keys:
        env_val = os.environ.get(v)
        if env_val:
            try:
                paths.add(str(Path(env_val).resolve()).lower())
            except (OSError, RuntimeError):
                continue
    return tuple(paths)

_RESERVED_NAMES_PATTERN: Final[re.Pattern] = re.compile(
    r'^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$', re.IGNORECASE
)

_KERNEL_BLOCKED_FILES: Final[frozenset[str]] = frozenset(
    ("pagefile.sys", "hiberfil.sys", "swapfile.sys", "dumpstack.log.tmp", "memory.dmp")
)

_KERNEL_BLOCKED_DIRS: Final[frozenset[str]] = frozenset(("config.msi", "installer"))

class _IntegrityCheck(NamedTuple):
    reason: ProtectionReason
    predicate: ViolationPredicate

class _CheckResult(NamedTuple):
    is_safe: bool
    reason: Optional[ProtectionReason] = None

@lru_cache(maxsize=1)
def is_running_as_admin() -> bool:
    """Verifica si el proceso actual tiene privilegios de administrador."""
    if os.name != 'nt':
        try: return os.geteuid() == 0
        except (AttributeError, OSError): return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError, ctypes.ArgumentError):
        return False

@lru_cache(maxsize=32)
def _is_virtual_drive(path_str: str) -> bool:
    """Identifica si una ruta reside en un volumen virtual/mapeado."""
    if os.name != 'nt' or not isinstance(path_str, str) or not path_str or _has_invalid_chars(path_str): return False
    try:
        drive = Path(path_str).anchor
        if not drive: return False
        buf = ctypes.create_unicode_buffer(512)
        res = ctypes.windll.kernel32.QueryDosDeviceW(drive.rstrip('\\'), buf, 512)
        if res > 0:
            device_path = buf.value
            return device_path.startswith("\\DosDevices\\") or device_path.startswith("\\??\\")
    except (AttributeError, OSError, ctypes.ArgumentError):
        return False 
    return False

def _is_volume_shadow_copy(path_str: str) -> bool:
    """Verifica si la ruta pertenece a una instantánea de volumen (solo lectura)."""
    if os.name != 'nt' or not isinstance(path_str, str) or not path_str or _has_invalid_chars(path_str): 
        return False
    return GLOBALROOT_SHADOW_PREFIX in path_str.upper()

def _is_file_owned_by_system(path_str: str) -> bool:
    """Verifica si un archivo pertenece a una cuenta de servicio protegida del S.O."""
    if os.name != 'nt' or not isinstance(path_str, str) or _has_invalid_chars(path_str): return False
    long_path = _to_long_path(path_str)
    
    advapi32 = ctypes.windll.advapi32
    kernel32 = ctypes.windll.kernel32
    sid_ptr = ctypes.c_void_p()
    try:
        res = advapi32.GetNamedSecurityInfoW(
            long_path, 1, 1, ctypes.byref(sid_ptr), None, None, None, None
        )
        if res == 0 and sid_ptr.value:
            sid_str = ctypes.create_unicode_buffer(128)
            if advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_str)):
                return sid_str.value.startswith(("S-1-5-18", "S-1-5-19", "S-1-5-20", "S-1-5-80"))
    except (AttributeError, OSError, ctypes.ArgumentError, TypeError):
        pass
    finally:
        if sid_ptr.value:
            kernel32.LocalFree(sid_ptr)
    return False

def _has_invalid_chars(path_str: Optional[str]) -> bool:
    """Previene inyección de caracteres BIDI y control."""
    if not isinstance(path_str, str) or not path_str: return True
    return bool(_BIDI_CONTROL_PATTERN.search(path_str))

def _is_spoofing_detected(text: str) -> bool:
    """Detecta ofuscación visual en cadenas de texto."""
    return bool(_BIDI_CONTROL_PATTERN.search(text))

def _is_path_empty_or_whitespace(path_str: str) -> bool:
    """Valida la integridad del contenido de una ruta."""
    return not isinstance(path_str, str) or not path_str or path_str.strip() == ""

def _is_unc_path(path_str: str) -> bool:
    """Identifica rutas de red UNC."""
    if not isinstance(path_str, str): return False
    return path_str.startswith(("\\\\", "//"))

def _is_unc_path_accessible(path_str: str) -> bool:
    """Verifica la conectividad de red antes de validar rutas UNC."""
    if not _is_unc_path(path_str) or os.name != 'nt' or _has_invalid_chars(path_str): return False
    kernel32 = ctypes.windll.kernel32
    old_error_mode = kernel32.SetErrorMode(0x0001 | 0x8000)
    try:
        return kernel32.GetDiskFreeSpaceW(path_str, None, None, None, None) != 0
    except (OSError, ctypes.ArgumentError): return False
    finally:
        kernel32.SetErrorMode(old_error_mode)

@lru_cache(maxsize=32)
def _is_reserved_device_name(name: str) -> bool:
    """Valida que el archivo no sea un alias de dispositivo reservado."""
    if not name: return False
    return bool(_RESERVED_NAMES_PATTERN.fullmatch(name))

def _is_device_file(path: Path) -> bool:
    """Verifica si la ruta es un nodo de dispositivo físico."""
    if not isinstance(path, Path): return False
    path_str = str(path).upper()
    if path_str.startswith(("\\\\.\\", "//./")): return True
    try:
        return _is_reserved_device_name(path.name.split('.')[0])
    except (AttributeError, ValueError): return False

@lru_cache(maxsize=128)
def _has_alternate_data_stream(path_name: str) -> bool:
    """Detecta streams NTFS, vector común de ocultamiento de malware."""
    return isinstance(path_name, str) and ":" in path_name and len(path_name.split(":")) > 2

def _is_system_directory_junction(path_str: str) -> bool:
    """Identifica puntos de unión de directorios NTFS."""
    if os.name != 'nt' or not isinstance(path_str, str) or not path_str or _has_invalid_chars(path_str): return False
    
    kernel32 = ctypes.windll.kernel32
    attrs = kernel32.GetFileAttributesW(_to_long_path(path_str))
    if attrs == INVALID_FILE_ATTRIBUTES:
        return False
    
    if attrs & Win32Attr.REPARSE_POINT:
        return True
    return False

def _is_file_in_use_by_system(path_str: str) -> bool:
    """Verifica si el archivo está bloqueado por otro proceso."""
    if os.name != 'nt' or not isinstance(path_str, str) or not path_str or _has_invalid_chars(path_str): return False
    if os.path.basename(path_str).lower() in _KERNEL_PROTECTED_FILES:
        return True
    
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateFileW(
        _to_long_path(path_str),
        0,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None,
        3,
        FILE_FLAG_BACKUP_SEMANTICS,
        None
    )
    if handle == INVALID_HANDLE_VALUE:
        return kernel32.GetLastError() in (ERROR_SHARING_VIOLATION, ERROR_WRITE_PROTECT)
    _validate_kernel_handles(handle)
    return False

@lru_cache(maxsize=32)
def _is_volume_readonly(path_str: Optional[str]) -> bool:
    """Verifica si un volumen está montado solo lectura."""
    if os.name != 'nt' or not isinstance(path_str, str) or not path_str or _has_invalid_chars(path_str): return False
    if _is_unc_path(path_str): return False
    try:
        drive = Path(path_str).anchor
        if not drive: return True
        serial = _get_volume_serial(drive)
        if not serial: return True
        flags = ctypes.c_ulong(0)
        kernel32 = ctypes.windll.kernel32
        old_error_mode = kernel32.SetErrorMode(0x0001 | 0x8000)
        try:
            if kernel32.GetVolumeInformationW(drive, None, 0, None, None, ctypes.byref(flags), None, 0) != 0:
                return bool(flags.value & 0x80000)
        finally:
            kernel32.SetErrorMode(old_error_mode)
    except (AttributeError, OSError, ctypes.ArgumentError, TypeError): 
        pass
    return True

@lru_cache(maxsize=32)
def _is_volume_read_only_at_root(path_str: Optional[str]) -> bool:
    """Verificación de solo lectura a nivel de raíz del volumen."""
    if os.name != 'nt' or not path_str or _has_invalid_chars(path_str): return False
    return _is_volume_readonly(Path(path_str).anchor)

@lru_cache(maxsize=32)
def _is_volume_busy_or_invalid(path_str: Optional[str]) -> bool:
    """Valida que el volumen responda correctamente a consultas de información."""
    if os.name != 'nt' or not isinstance(path_str, str) or not path_str or _has_invalid_chars(path_str): return False
    if _is_unc_path(path_str): return not _is_unc_path_accessible(path_str)
    
    kernel32 = ctypes.windll.kernel32
    drive = Path(path_str).anchor
    old_error_mode = kernel32.SetErrorMode(0x0001 | 0x8000)
    try:
        # Intenta obtener información del volumen para verificar si la unidad está lista
        if kernel32.GetVolumeInformationW(drive, None, 0, None, None, None, None, 0) == 0:
            err = kernel32.GetLastError()
            return err not in (ERROR_DEVICE_NOT_AVAILABLE, ERROR_WRITE_PROTECT)
        return False
    except (OSError, PermissionError, AttributeError, TypeError, ctypes.ArgumentError):
        return True
    finally:
        kernel32.SetErrorMode(old_error_mode)

@lru_cache(maxsize=32)
def _get_drive_type(root: str) -> int:
    """Obtiene el tipo de unidad física."""
    try: return ctypes.windll.kernel32.GetDriveTypeW(root)
    except (OSError, AttributeError, ctypes.ArgumentError): return DRIVE_UNKNOWN

@lru_cache(maxsize=32)
def _is_volume_removable_media(path_str: Optional[str]) -> bool:
    """Detecta si la ruta pertenece a unidades extraíbles."""
    if os.name != 'nt' or not isinstance(path_str, str) or not path_str or _has_invalid_chars(path_str): return False
    if _is_unc_path(path_str): return False
    try:
        return _get_drive_type(Path(path_str).anchor) == DRIVE_REMOVABLE
    except (AttributeError, OSError, ctypes.ArgumentError): pass
    return False

@lru_cache(maxsize=32)
def _is_volume_compressed_or_encrypted(path_str: Optional[str]) -> bool:
    """Detecta volúmenes con características NTFS especiales (EFS, Compresión)."""
    if os.name != 'nt' or not isinstance(path_str, str) or not path_str or _has_invalid_chars(path_str): return False
    if _is_unc_path(path_str): return False
    try:
        root = Path(path_str).anchor
        flags = ctypes.c_ulong(0)
        kernel32 = ctypes.windll.kernel32
        old_error_mode = kernel32.SetErrorMode(0x0001 | 0x8000)
        try:
            if kernel32.GetVolumeInformationW(root, None, 0, None, None, ctypes.byref(flags), None, 0) != 0:
                return bool(flags.value & (0x10 | 0x20000))
        finally:
            kernel32.SetErrorMode(old_error_mode)
    except (AttributeError, OSError, ctypes.ArgumentError): pass
    return False

def _is_kernel_managed(path_str: str) -> bool:
    """Verifica si la ruta corresponde a zonas protegidas por el sistema."""
    if not isinstance(path_str, str) or not path_str or _has_invalid_chars(path_str): return False
    
    path_lower = path_str.lower()
    base_name = os.path.basename(path_lower)
    
    if base_name in _KERNEL_BLOCKED_FILES or base_name in _KERNEL_PROTECTED_FILES:
        return True
    
    if any(d in path_lower for d in _KERNEL_BLOCKED_DIRS):
        return True
        
    return path_lower.startswith(_get_app_managed_prefixes())

@lru_cache(maxsize=256)
def _is_sensitive_extension(ext: str) -> bool:
    """Verifica si una extensión de archivo es crítica."""
    return isinstance(ext, str) and ext.lower() in SENSITIVE_EXTENSIONS

def _rule(reason: ProtectionReason, predicate: ViolationPredicate) -> _IntegrityCheck:
    """Crea un objeto de validación para el pipeline de integridad."""
    return _IntegrityCheck(reason, predicate)

def _validate_symlink_loop_and_traversal(path: Path) -> None:
    """
    Evita ataques de agotamiento por recursividad de enlaces simbólicos.
    
    POR QUÉ: Un atacante podría crear un ciclo infinito de directorios mediante 
    puntos de unión. Esta función limita la profundidad de resolución para 
    evitar el bloqueo del proceso.
    """
    try:
        visited = set()
        current = path
        while current.is_symlink() or _is_system_directory_junction(str(current)):
            resolved = _get_final_path_normalized(current)
            if resolved in visited:
                raise UnsafePathError("Referencia circular (bucle simbólico).", SafetyValidationErrorCode.CIRCULAR_REFERENCE, SafetyValidationCategory.INTEGRITY)
            visited.add(resolved)
            current = resolved
            if len(visited) > MAX_REPARSE_DEPTH:
                raise UnsafePathError("Profundidad de reparse point excesiva.", SafetyValidationErrorCode.REPARSE_POINT_DETECTED, SafetyValidationCategory.INTEGRITY)
    except (OSError, PermissionError, RuntimeError):
        pass

def _get_volume_violation(path_str: str, anchor: str, is_unc: bool) -> tuple[bool, str, SafetyValidationErrorCode]:
    """Evalúa violaciones a nivel de volumen durante la validación de seguridad."""
    constraints: list[VolumeViolation] = [
        VolumeViolation(_is_volume_shadow_copy(path_str), "Volumen de instantánea bloqueado.", SafetyValidationErrorCode.VOLUME_SHADOW_COPY),
        VolumeViolation(_is_volume_busy_or_invalid(path_str), "Volumen inaccesible o ocupado.", SafetyValidationErrorCode.IO_ERROR),
        VolumeViolation(is_unc and not _is_unc_path_accessible(path_str), "Recurso de red inaccesible.", SafetyValidationErrorCode.UNC_PATH),
        VolumeViolation(not is_unc and _get_drive_type(anchor) == DRIVE_REMOTE, "Unidad de red bloqueada.", SafetyValidationErrorCode.IO_ERROR),
        VolumeViolation(not is_unc and _get_drive_type(anchor) == DRIVE_REMOVABLE, "Unidad extraíble bloqueada.", SafetyValidationErrorCode.REMOVABLE_DRIVE_DETECTED),
        VolumeViolation(not is_unc and (_get_drive_type(anchor) == DRIVE_CDROM or _is_volume_readonly(path_str) or _is_volume_read_only_at_root(path_str)), "Volumen de solo lectura.", SafetyValidationErrorCode.VOLUME_READ_ONLY),
        VolumeViolation(not is_unc and _is_volume_compressed_or_encrypted(path_str), "Volumen cifrado o comprimido.", SafetyValidationErrorCode.VOLUME_RESTRICTED),
        VolumeViolation(not is_unc and _is_virtual_drive(path_str), "Unidad virtual bloqueada.", SafetyValidationErrorCode.VIRTUAL_DRIVE_DETECTED)
    ]
    for v in constraints:
        if v.condition:
            return True, v.error_msg, v.code
    
    if not is_unc and os.path.ismount(anchor):
        if _is_system_directory_junction(anchor):
            return True, "Punto de montaje raíz crítico detectado.", SafetyValidationErrorCode.MOUNT_POINT_DETECTED
            
    return False, "", SafetyValidationErrorCode.GENERIC

def _validate_drive_restrictions(target_path: Path) -> None:
    """Asegura que el volumen es apto para escrituras seguras."""
    path_s = str(target_path)
    anchor = target_path.anchor
    if not anchor: return

    is_unc = _is_unc_path(path_s)
    if not _get_volume_serial(anchor) and not is_unc:
        raise UnsafePathError("Volumen sin serial detectable.", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.ENVIRONMENT)

    is_violated, msg, code = _get_volume_violation(path_s, anchor, is_unc)
    if is_violated:
        raise UnsafePathError(msg, code, SafetyValidationCategory.ENVIRONMENT)

def _evaluate_security_rules(state: SafetyState) -> None:
    """Ejecuta todos los validadores de integridad registrados en el mapa."""
    fid = str(state.file_id)
    cache_key = f"sec_{fid}"
    if _get_from_cache(cache_key) == "fail":
        raise UnsafePathError("Acceso bloqueado: ruta insegura.", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.INTEGRITY)
    if _get_from_cache(cache_key) == "pass":
        return

    for reason, predicate in _VALIDATOR_MAP.items():
        try:
            if predicate(state.path, state.stat_result, state.descriptor):
                _set_cache(cache_key, "fail")
                code = _REASON_TO_CODE.get(reason, SafetyValidationErrorCode.GENERIC)
                raise UnsafePathError(f"Integridad comprometida: {reason.name}", code, SafetyValidationCategory.INTEGRITY)
        except (OSError, PermissionError, AttributeError, TypeError):
            continue
    
    _set_cache(cache_key, "pass")

def _get_path_stat_robust(path: Path) -> os.stat_result:
    """Obtiene los metadatos de un archivo manejando fallos comunes de la API."""
    if not path or _has_invalid_chars(str(path)):
        raise UnsafePathError(f"Ruta inválida: {path}", SafetyValidationErrorCode.INVALID_CHARS, SafetyValidationCategory.INTEGRITY)
    
    try:
        # Verificamos si existe antes de stat para evitar errores de I/O en rutas inexistentes
        if not path.exists():
            raise UnsafePathError(f"Archivo inexistente: {path.name}", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.INTEGRITY)
        return path.stat()
    except (OSError, PermissionError) as e:
        err_code = getattr(e, 'winerror', getattr(e, 'errno', 0))
        if err_code in (errno.ENOENT, ERROR_FILE_NOT_FOUND):
            raise UnsafePathError(f"Archivo inexistente: {path.name}", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.INTEGRITY)
        if err_code in (errno.EACCES, ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION, ERROR_WRITE_PROTECT):
            raise UnsafePathError(f"Acceso denegado/bloqueado: {path.name}", SafetyValidationErrorCode.ACCESS_DENIED, SafetyValidationCategory.INTEGRITY)
        raise UnsafePathError(f"Fallo al obtener estado: {e}", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.INTEGRITY)

def _check_file_integrity(state: SafetyState) -> None:
    """Pipeline de validación de integridad previa a operaciones de escritura."""
    if _get_from_cache(f"sec_{state.file_id}") == "fail":
        raise UnsafePathError("Acceso bloqueado: ruta insegura.", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.INTEGRITY)
        
    try:
        current_stat = _get_path_stat_robust(state.path)
        _validate_consistent_file_identity(state.path, state.file_id)

        is_reg_original = bool(stat.S_ISREG(state.stat_result.st_mode))
        is_reg_current = bool(stat.S_ISREG(current_stat.st_mode))
        if is_reg_original != is_reg_current:
            raise UnsafePathError(f"Cambio de tipo detectado (TOCTOU): {state.path.name}", SafetyValidationErrorCode.TOCTOU_VIOLATION, SafetyValidationCategory.INTEGRITY)
        
        if is_reg_original:
            if state.stat_result.st_size > MAX_FILE_SIZE:
                 raise UnsafePathError(f"Archivo excede tamaño máximo: {state.path.name}", SafetyValidationErrorCode.FILE_TOO_LARGE, SafetyValidationCategory.INTEGRITY)
            if state.stat_result.st_size == 0:
                 raise UnsafePathError(f"Archivo vacío bloqueado: {state.path.name}", SafetyValidationErrorCode.EMPTY_FILE, SafetyValidationCategory.INTEGRITY)

        _evaluate_security_rules(state)
    except (UnsafePathError, OSError, PermissionError):
        raise
    except Exception as e:
        raise UnsafePathError(f"Fallo crítico durante integridad: {e}", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.INTEGRITY)

@lru_cache(maxsize=512)
def _is_readonly(path_str: str) -> bool:
    """Verifica si el atributo Read-Only está activo en un archivo."""
    if not isinstance(path_str, str) or not path_str or _has_invalid_chars(path_str): return True
    try:
        return bool(_get_file_attrs(path_str) & Win32Attr.READONLY)
    except (OSError, PermissionError, AttributeError, TypeError):
        return True

def _validate_access_permissions(path: Path) -> None:
    """Valida permisos de lectura y escritura del sistema de archivos."""
    if not isinstance(path, Path): raise UnsafePathError("Tipo de ruta inválido", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.STRUCTURE)
    try:
        if not os.access(path, os.R_OK):
            raise UnsafePathError("Permisos de lectura denegados.", SafetyValidationErrorCode.ACCESS_DENIED, SafetyValidationErrorCode.PERMISSION)
        if not os.access(path, os.W_OK):
            raise UnsafePathError("Permisos de escritura denegados.", SafetyValidationErrorCode.WRITE_ACCESS_DENIED, SafetyValidationErrorCode.PERMISSION)
    except (OSError, PermissionError, AttributeError):
        raise UnsafePathError("Error de acceso al validar permisos.", SafetyValidationErrorCode.ACCESS_DENIED, SafetyValidationErrorCode.PERMISSION)

def _validate_volume_integrity(path: Path) -> None:
    """Asegura que el volumen es seguro para las operaciones requeridas."""
    if os.name != 'nt': return
    try:
        _validate_drive_restrictions(path)
        if os.path.ismount(path):
            final = _get_final_path_normalized(path)
            if not final.drive == path.drive:
                 raise UnsafePathError(f"Punto de montaje en volumen externo: {path}", SafetyValidationErrorCode.MOUNT_POINT_DETECTED, SafetyValidationCategory.ENVIRONMENT)
            raise UnsafePathError(f"Punto de montaje bloqueado: {path}", SafetyValidationErrorCode.MOUNT_POINT_DETECTED, SafetyValidationCategory.ENVIRONMENT)
    except UnsafePathError:
        raise
    except (OSError, PermissionError, AttributeError, TypeError):
        raise UnsafePathError("Error validando integridad de volumen.", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.ENVIRONMENT)

@lru_cache(maxsize=512)
def _normalize_resolved(path_str: str) -> Path:
    """Resuelve la ubicación absoluta y física de un archivo."""
    if not path_str or _is_device_path(path_str) or _has_invalid_chars(path_str): return Path(path_str)
    try:
        p = Path(path_str)
        if not p.exists() and not _is_system_directory_junction(str(p.parent)):
            return p.absolute()
            
        parent = p.parent
        if os.name == 'nt' and parent.exists() and _is_system_directory_junction(str(parent)):
             _validate_symlink_loop_and_traversal(p)
             
        return p.resolve(strict=False)
    except (OSError, RuntimeError, PermissionError, ValueError, TypeError, AttributeError):
        return p.absolute()

@lru_cache(maxsize=512)
def normalize(path: PathLike) -> Path:
    """Limpia y normaliza la ruta antes de realizar validaciones."""
    if path is None: raise UnsafePathError("Ruta nula recibida.", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.STRUCTURE)
    path_str = str(path).strip()
    
    if os.name == 'nt' and (path_str.endswith('.') or path_str.endswith(' ')):
        raise UnsafePathError("Ruta con terminación inválida.", SafetyValidationErrorCode.INVALID_CHARS, SafetyValidationCategory.STRUCTURE)
    
    if os.name == 'nt' and _is_path_too_long(path_str):
        if not path_str.startswith(LONG_PATH_PREFIX):
             raise UnsafePathError("Ruta demasiado larga.", SafetyValidationErrorCode.PATH_TOO_LONG, SafetyValidationErrorCode.STRUCTURE)

    if _is_path_empty_or_whitespace(path_str): raise UnsafePathError("Entrada de ruta vacía.", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.STRUCTURE)
    if unicodedata.normalize('NFKC', path_str) != path_str:
         raise UnsafePathError("Ruta contiene secuencias Unicode sospechosas.", SafetyValidationErrorCode.SUSPICIOUS_ENCODING, SafetyValidationCategory.STRUCTURE)
    
    try:
        p = Path(path_str)
        resolved = _normalize_resolved(path_str)
        
        if len(p.parts) > MAX_DIRECTORY_DEPTH:
            raise UnsafePathError("Profundidad de ruta excesiva.", SafetyValidationErrorCode.PATH_TOO_DEEP, SafetyValidationCategory.STRUCTURE)
        
        if _is_device_file(p): raise UnsafePathError("Acceso a dispositivo bloqueado.", SafetyValidationErrorCode.DEVICE_FILE_DETECTED, SafetyValidationCategory.STRUCTURE)
        if _has_alternate_data_stream(p.name): raise UnsafePathError("Flujo de datos alternativo detectado.", SafetyValidationErrorCode.ADS_DETECTED, SafetyValidationCategory.STRUCTURE)
        if ".." in p.parts: raise UnsafePathError("Path traversal detectado.", SafetyValidationErrorCode.OUT_OF_BOUNDS, SafetyValidationCategory.STRUCTURE)
        
        return resolved
    except (OSError, PermissionError, RuntimeError, ValueError, TypeError, AttributeError) as e:
        raise UnsafePathError(f"Error al normalizar ruta {path_str}: {e}", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.STRUCTURE)

def is_absolute_path_allowed(path: PathLike) -> bool:
    """Verifica si la ruta provista es absoluta."""
    try: return Path(path).is_absolute()
    except (TypeError, ValueError, AttributeError): return False

def is_drive_root(path: PathLike) -> bool:
    """Verifica si la ruta apunta a la raíz del volumen."""
    try:
        if _is_unc_path(str(path)): return False
        p = normalize(path)
        return p == Path(p.anchor)
    except (UnsafePathError, TypeError, OSError, AttributeError): return True

@lru_cache(maxsize=512)
def is_protected_path(path: PathLike) -> bool:
    """Audita si una ruta reside en directorios del sistema."""
    if path is None: return True
    path_str = str(path)
    if _is_unc_path(path_str): return False
    
    path_parts = Path(path_str).parts
    if any(p.lower() in PROTECTED_DIR_NAMES for p in path_parts):
        return True

    cache_key = f"prot_{path_str}"
    cached = _get_from_cache(cache_key)
    if cached is not None: return cached

    try:
        resolved_path = str(Path(path_str).resolve())
        norm_p = Path(resolved_path)
        norm_str = resolved_path.lower()
        
        is_protected = any(part.lower() in PROTECTED_DIR_NAMES for part in norm_p.parts)
        if not is_protected:
            is_protected = any(norm_str.startswith(root) for root in _get_system_root_paths())
            
        if not is_protected:
            attrs = _get_file_attrs(norm_str)
            is_protected = (attrs != INVALID_FILE_ATTRIBUTES and (attrs & (Win32Attr.SYSTEM | Win32Attr.HIDDEN | Win32Attr.REPARSE_POINT))) or len(norm_p.parts) <= 1
        
        _set_cache(cache_key, is_protected)
        return is_protected
    except (OSError, AttributeError, ValueError, TypeError, RuntimeError):
        return True

def _get_final_path_normalized(p: Path) -> Path:
    """
    Obtiene la ruta física resolviendo reparse points.
    
    POR QUÉ: Para validar si una ruta que parece simple (como una carpeta en el 
    perfil de usuario) en realidad redirige a una carpeta crítica del sistema.
    """
    if os.name != 'nt' or _has_invalid_chars(str(p)):
        try:
            return p.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            return p.absolute()
    
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateFileW(
        _to_long_path(str(p)), 0, FILE_SHARE_READ, None, 3, FILE_FLAG_BACKUP_SEMANTICS, None
    )
    if handle == INVALID_HANDLE_VALUE:
        try:
            return p.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            return p.absolute()
    try:
        buf = ctypes.create_unicode_buffer(1024)
        if kernel32.GetFinalPathNameByHandleW(handle, buf, 1024, 0) > 0:
            final = Path(buf.value)
            if _is_system_directory_junction(str(p)):
                raise UnsafePathError("Operar sobre punto de unión es inseguro.", SafetyValidationErrorCode.REPARSE_POINT_DETECTED, SafetyValidationCategory.INTEGRITY)
            if final.anchor != p.anchor and not _is_unc_path(str(p)):
                raise UnsafePathError("Redirección fuera de volumen.", SafetyValidationErrorCode.REPARSE_POINT_DETECTED, SafetyValidationCategory.INTEGRITY)
            if any(d in str(final).lower().split(os.sep) for d in _SYSTEM_CRITICAL_DIRS):
                raise UnsafePathError("Redirección hacia carpeta crítica.", SafetyValidationErrorCode.PROTECTED_SYSTEM_PATH, SafetyValidationCategory.INTEGRITY)
            return final
        return p.resolve(strict=False)
    except (ctypes.ArgumentError, OSError, Exception) as e:
        raise UnsafePathError(f"Error resolviendo ruta física: {e}", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.INTEGRITY)
    finally:
        _validate_kernel_handles(handle)

@lru_cache(maxsize=512)
def is_within_directory(child: PathLike, parent: PathLike, allow_equal: bool = False) -> bool:
    """Verifica si `child` es un descendiente de `parent`."""
    if child is None or parent is None: return False
    try:
        c_path = normalize(child)
        p_path = normalize(parent)
        if is_drive_root(c_path) or is_protected_path(str(c_path)): return False
        
        if os.name == 'nt' and _is_system_directory_junction(str(p_path)):
             return False

        final_c = _get_final_path_normalized(c_path)
        final_p = _get_final_path_normalized(p_path)
        
        if final_c.anchor != final_p.anchor: return False
        
        return final_c.is_relative_to(final_p) if allow_equal else (final_c.is_relative_to(final_p) and final_c != final_p)
    except (UnsafePathError, TypeError, OSError, RuntimeError, ValueError, AttributeError): return False

@lru_cache(maxsize=512)
def is_sensitive_file(path: PathLike) -> bool:
    """Verifica si el archivo es considerado sensible."""
    if path is None: return True
    try: 
        p = Path(path)
        if p.name.lower() in _KERNEL_PROTECTED_FILES: return True
        return _is_sensitive_extension(p.suffix)
    except (TypeError, ValueError, OSError, AttributeError): return True 

def _is_device_path(path_str: str) -> bool:
    """Verifica si es un path de dispositivo."""
    return any(path_str.startswith(p) for p in ("\\\\.\\", "\\\\?\\", "//./"))

def _validate_structural_safety(target_path: Path, path_string: str) -> None:
    """Audita la integridad estructural de la ruta."""
    cache_key = f"struct_{path_string}"
    if _get_from_cache(cache_key):
        return

    try:
        if _is_system_directory_junction(str(target_path)):
             raise UnsafePathError("Operación sobre punto de unión prohibida.", SafetyValidationErrorCode.REPARSE_POINT_DETECTED, SafetyValidationCategory.STRUCTURE)

        final_p = _get_final_path_normalized(target_path)
        if final_p != target_path.resolve(strict=False):
             if _is_system_directory_junction(str(target_path.parent)):
                  raise UnsafePathError("Padre es reparse point prohibido.", SafetyValidationErrorCode.REPARSE_POINT_DETECTED, SafetyValidationCategory.STRUCTURE)
    except (AttributeError, OSError, TypeError):
        pass

    checks = [
        (target_path.is_symlink(), "Símbolo de enlace prohibido.", SafetyValidationErrorCode.REPARSE_POINT_DETECTED),
        (len(target_path.name) > MAX_FILENAME_LENGTH, "Nombre de archivo demasiado largo.", SafetyValidationErrorCode.FILENAME_TOO_LONG),
        (_is_spoofing_detected(path_string), "Secuencias de escape visual detectadas.", SafetyValidationErrorCode.INVALID_CHARS),
        (_is_device_path(path_string) or _is_device_file(target_path), "Namespace de dispositivos prohibido.", SafetyValidationErrorCode.DEVICE_FILE_DETECTED),
        (_is_unc_path(path_string) and not _is_unc_path_accessible(path_string), "Rutas UNC/Red inaccesibles.", SafetyValidationErrorCode.UNC_PATH),
        ("\0" in path_string, "Inyección de carácter nulo.", SafetyValidationErrorCode.NULL_CHAR),
        (_has_invalid_chars(path_string), "Caracteres inválidos detectados.", SafetyValidationErrorCode.INVALID_CHARS),
        (unicodedata.normalize('NFKC', path_string) != path_string, "Codificación sospechosa.", SafetyValidationErrorCode.SUSPICIOUS_ENCODING),
        (_RESERVED_NAMES_PATTERN.fullmatch(target_path.name), "Nombre de dispositivo reservado.", SafetyValidationErrorCode.RESERVED_NAME)
    ]
    
    for condition, msg, code in checks:
        if condition:
            raise UnsafePathError(msg, code, SafetyValidationCategory.STRUCTURE)

    _validate_path_depth_and_root_access(target_path)
    _set_cache(cache_key, True)

def _validate_path_depth_and_root_access(target_path: Path) -> None:
    """Verifica la profundidad de directorios para mitigar ataques de recursión."""
    try:
        t_parts = target_path.parts
        if not t_parts or (len(t_parts) == 1 and t_parts[0] == os.sep):
             raise UnsafePathError("Ruta raíz no permitida.", SafetyValidationErrorCode.ROOT_ACCESS, SafetyValidationCategory.STRUCTURE)
        if len(t_parts) == 1 and target_path == Path(target_path.anchor):
             raise UnsafePathError("Operación sobre raíz prohibida.", SafetyValidationErrorCode.ROOT_ACCESS, SafetyValidationErrorCode.ROOT_ACCESS)
        if len(t_parts) > MAX_DIRECTORY_DEPTH:
             raise UnsafePathError("Profundidad de directorio excesiva.", SafetyValidationErrorCode.PATH_TOO_DEEP, SafetyValidationCategory.STRUCTURE)
    except (AttributeError, TypeError, ValueError):
        raise UnsafePathError("Estructura de ruta inválida.", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.STRUCTURE)

def _validate_security_descriptor_attributes(sd: SecurityDescriptor) -> None:
    """Verifica atributos de seguridad avanzados."""
    if not isinstance(sd, SecurityDescriptor):
        raise UnsafePathError("Descriptor de seguridad corrupto.", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.INTEGRITY)
    
    if sd.is_protected_system and not is_running_as_admin():
        raise UnsafePathError("Protección: Acceso denegado a archivo de sistema.", SafetyValidationErrorCode.PROTECTED_SYSTEM_PATH, SafetyValidationErrorCode.PERMISSION)
    if sd.has_flag(Win32Attr.OFFLINE):
        raise UnsafePathError("Protección: Archivo offline.", SafetyValidationErrorCode.OFFLINE_FILE, SafetyValidationErrorCode.INTEGRITY)
    if sd.is_reparse:
        raise UnsafePathError("Protección: Redirección no autorizada.", SafetyValidationErrorCode.REPARSE_POINT_DETECTED, SafetyValidationCategory.INTEGRITY)
    if sd.has_flag(Win32Attr.SPARSE_FILE):
        raise UnsafePathError("Protección: Archivo disperso prohibido.", SafetyValidationErrorCode.SPARSE_FILE_DETECTED, SafetyValidationCategory.INTEGRITY)

def _check_container_permissions(target_path: Path) -> None:
    """Verifica permisos de escritura en la carpeta contenedora."""
    if _is_unc_path(str(target_path)):
        raise UnsafePathError("Protección: Operación en red no permitida.", SafetyValidationErrorCode.UNC_PATH, SafetyValidationCategory.PERMISSION)
    try:
        parent = target_path.parent
        if parent.exists():
            if _is_system_directory_junction(str(parent)):
                raise UnsafePathError("Protección: Operar en punto de reparseo prohibido.", SafetyValidationErrorCode.REPARSE_POINT_DETECTED, SafetyValidationCategory.INTEGRITY)
            if parent == Path(parent.anchor) or os.path.ismount(parent):
                raise UnsafePathError("Protección: Operar en raíz o punto de montaje prohibido.", SafetyValidationErrorCode.ROOT_ACCESS, SafetyValidationErrorCode.ROOT_ACCESS)
            if not os.access(parent, os.W_OK):
                raise UnsafePathError("Directorio contenedor sin permisos de escritura.", SafetyValidationErrorCode.WRITE_ACCESS_DENIED, SafetyValidationCategory.PERMISSION)
    except (OSError, PermissionError, AttributeError):
        pass

def _is_unsupported_ntfs_attribute(sd: SecurityDescriptor) -> bool:
    """Valida atributos de sistema de archivos no soportados para seguridad."""
    return sd.has_flag(Win32Attr.COMPRESSED) or sd.has_flag(Win32Attr.ENCRYPTED) or sd.has_flag(Win32Attr.SPARSE_FILE)

def _validate_preconditions(ctx: PathContext) -> None:
    """Ejecuta el protocolo de validación antes de la manipulación."""
    if not ctx or not ctx.path or _has_invalid_chars(ctx.path_str):
        raise UnsafePathError("Contexto de ruta inválido.", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.STRUCTURE)
    if not is_absolute_path_allowed(ctx.path):
        raise UnsafePathError("Solo se permiten rutas absolutas.", SafetyValidationErrorCode.RELATIVE_PATH_NOT_ALLOWED, SafetyValidationCategory.STRUCTURE)
    if _is_device_path(ctx.path_str):
        raise UnsafePathError("Uso de rutas de dispositivo prohibido.", SafetyValidationErrorCode.DEVICE_FILE_DETECTED, SafetyValidationCategory.PERMISSION)
    
    _check_container_permissions(ctx.path)
    
    if os.name == 'nt':
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateFileW(_to_long_path(ctx.path_str), 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, None, 3, FILE_FLAG_BACKUP_SEMANTICS, None)
        if handle != INVALID_HANDLE_VALUE:
            try:
                info = BY_HANDLE_FILE_INFORMATION()
                if kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
                    if info.dwFileAttributes & Win32Attr.SPARSE_FILE:
                        raise UnsafePathError("Protección: Archivo disperso detectado.", SafetyValidationErrorCode.SPARSE_FILE_DETECTED, SafetyValidationCategory.INTEGRITY)
                    if info.dwFileAttributes & Win32Attr.REPARSE_POINT == 0 and info.nNumberOfLinks == 0:
                        raise UnsafePathError("Protección: Operación sobre handle de dispositivo detectada.", SafetyValidationErrorCode.DEVICE_FILE_DETECTED, SafetyValidationCategory.INTEGRITY)
            finally:
                _validate_kernel_handles(handle)

    if os.name == 'nt' and _is_system_directory_junction(ctx.path_str):
        raise UnsafePathError("Protección: No se permite operar sobre puntos de unión.", SafetyValidationErrorCode.REPARSE_POINT_DETECTED, SafetyValidationCategory.INTEGRITY)

    try:
        if hasattr(sys, 'executable') and sys.executable:
            app_path = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path.cwd()
            if ctx.path.resolve().is_relative_to(app_path):
                raise UnsafePathError("Protección: No se puede modificar la aplicación.", SafetyValidationErrorCode.APP_DIRECTORY_VIOLATION, SafetyValidationCategory.PERMISSION)
    except (ValueError, TypeError, AttributeError, RuntimeError, OSError):
        pass

    if is_running_as_admin():
        sd = ctx.guard.get_descriptor()
        if (sd.has_flag(Win32Attr.SYSTEM) or sd.has_flag(Win32Attr.HIDDEN)) and not _is_kernel_managed(ctx.path_str):
            raise UnsafePathError("Acceso denegado (archivo protegido).", SafetyValidationErrorCode.ADMIN_PRIVILEGE_VIOLATION, SafetyValidationErrorCode.PERMISSION)
        if _is_file_owned_by_system(ctx.path_str) or _is_kernel_managed(ctx.path_str):
            raise UnsafePathError("Acceso denegado (recurso del sistema).", SafetyValidationErrorCode.ADMIN_PRIVILEGE_VIOLATION, SafetyValidationErrorCode.PERMISSION)

    try:
        p = ctx.path
        for parent in [p] + list(p.parents):
            if os.name == 'nt' and _is_system_directory_junction(str(parent)):
                raise UnsafePathError("Protección: Operar en punto de unión prohibido.", SafetyValidationErrorCode.REPARSE_POINT_DETECTED, SafetyValidationCategory.INTEGRITY)

        file_id = _get_file_id(ctx.path_str)
        if _get_from_cache(f"sec_{file_id}") == "fail":
            raise UnsafePathError("Acceso bloqueado: ruta insegura.", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.INTEGRITY)
        
        if p.exists() and not _is_file_accessible_with_retry(ctx.path_str, require_write=True):
            raise UnsafePathError("Archivo bloqueado por otro proceso.", SafetyValidationErrorCode.FILE_IN_USE, SafetyValidationCategory.INTEGRITY)
        
        if _is_volume_shadow_copy(ctx.path_str):
            raise UnsafePathError("Operación bloqueada en volumen de instantánea.", SafetyValidationErrorCode.VOLUME_SHADOW_COPY, SafetyValidationCategory.INTEGRITY)

        sd = ctx.guard.get_descriptor()
        if sd:
            _validate_security_descriptor_attributes(sd)
            if _is_unsupported_ntfs_attribute(sd):
                raise UnsafePathError("Protección: Archivo comprimido, cifrado o disperso.", SafetyValidationErrorCode.ENCRYPTED_OR_COMPRESSED, SafetyValidationCategory.INTEGRITY)
            if any(ctx.path_str.lower().startswith(p_val) for p_val in _get_app_managed_prefixes()):
                raise UnsafePathError("Acceso denegado (archivo de usuario/configuración).", SafetyValidationErrorCode.USER_PROFILE_PROTECTION, SafetyValidationCategory.PERMISSION)
        else:
            raise UnsafePathError("Protección: Descriptor de seguridad no disponible.", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.INTEGRITY)
        
        _validate_volume_integrity(ctx.path)
    except UnsafePathError:
        raise
    except (OSError, AttributeError, TypeError, ValueError):
        raise UnsafePathError("Error accediendo a precondiciones de seguridad.", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.INTEGRITY)

def _validate_boundary_conditions(target_path: Path, root_directory: Optional[PathLike]) -> None:
    """Verifica límites de alcance del filesystem."""
    if root_directory:
        try:
            rd_path = Path(root_directory)
            if not rd_path.is_absolute():
                raise UnsafePathError("Directorio base debe ser absoluto.", SafetyValidationErrorCode.RELATIVE_PATH_NOT_ALLOWED, SafetyValidationCategory.STRUCTURE)
            if not is_within_directory(target_path, rd_path, allow_equal=True):
                raise UnsafePathError("Fuera de alcance permitido.", SafetyValidationErrorCode.OUT_OF_BOUNDS, SafetyValidationErrorCode.OUT_OF_BOUNDS)
        except (TypeError, ValueError, OSError, AttributeError):
            raise UnsafePathError("Directorio base inválido.", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.STRUCTURE)

    if is_protected_path(str(target_path)):
        raise UnsafePathError("Ruta en directorio del sistema bloqueada.", SafetyValidationErrorCode.PROTECTED_SYSTEM_PATH, SafetyValidationErrorCode.PERMISSION)
    
    try:
        app_root = _normalize_resolved(str(Path.cwd()))
        if target_path == app_root or app_root in target_path.parents:
            raise UnsafePathError("Modificación de App denegada.", SafetyValidationErrorCode.OUT_OF_BOUNDS, SafetyValidationCategory.PERMISSION)
    except (OSError, RuntimeError, ValueError, AttributeError): pass
    if is_drive_root(target_path):
        raise UnsafePathError("Acceso a raíz denegado.", SafetyValidationErrorCode.ROOT_ACCESS, SafetyValidationErrorCode.ROOT_ACCESS)

def _validate_ntfs_reparse_redirection(path: Path, base_dir: Optional[Path]) -> None:
    """Audita redirecciones NTFS."""
    for p in [path] + list(path.parents):
        if _is_system_directory_junction(str(p)):
            try:
                _validate_symlink_loop_and_traversal(p)
                final_path = _get_final_path_normalized(p)
                if base_dir and not final_path.is_relative_to(base_dir):
                    raise UnsafePathError(f"Redirección insegura en reparse point: {p}", SafetyValidationErrorCode.REPARSE_POINT_DETECTED, SafetyValidationCategory.INTEGRITY)
            except (OSError, PermissionError, AttributeError):
                continue

def _validate_path_components(path: Path) -> None:
    """Audita componentes de ruta para prevenir recursividad maliciosa."""
    try:
        resolved_path = _get_final_path_normalized(path)
        anchor = Path(resolved_path.anchor)
        parts = resolved_path.parts
        visited: set[Path] = set()

        if len(parts) > MAX_DIRECTORY_DEPTH:
            raise UnsafePathError("Ruta demasiado profunda.", SafetyValidationErrorCode.PATH_TOO_DEEP, SafetyValidationCategory.STRUCTURE)

        for i in range(1, len(parts) + 1):
            node = anchor.joinpath(*parts[:i])
            _verify_path_integrity_at_node(node, visited)
            
        _validate_no_reparse_traversal(path)
    except (OSError, AttributeError, RuntimeError):
        pass

def _verify_path_integrity_at_node(node: Path, visited: set[Path]) -> None:
    """Audita la integridad de un nodo en el camino hacia la ruta final."""
    if _is_spoofing_detected(node.name):
        raise UnsafePathError(f"Spoofing de nombres: {node.name}", SafetyValidationErrorCode.INVALID_CHARS, SafetyValidationCategory.STRUCTURE)
    
    try:
        if node.exists() or _is_system_directory_junction(str(node)):
            resolved = node.resolve(strict=False)
            if resolved in visited:
                raise UnsafePathError(f"Referencia circular: {node}", SafetyValidationErrorCode.CIRCULAR_REFERENCE, SafetyValidationCategory.INTEGRITY)
            visited.add(resolved)
            
            if _is_system_directory_junction(str(node)):
                if _get_final_path_normalized(node) is None:
                    raise UnsafePathError(f"Punto de reparse inaccesible: {node}", SafetyValidationErrorCode.REPARSE_POINT_DETECTED, SafetyValidationCategory.INTEGRITY)
    except (OSError, RuntimeError, PermissionError, AttributeError):
        pass

def _validate_no_reparse_traversal(path: Path) -> None:
    """Audita que la resolución de la ruta permanezca dentro del volumen."""
    root_anchor = Path(path.anchor)
    current = root_anchor
    for part in path.parts[1:]:
        current = current / part
        if current.is_symlink() or _is_system_directory_junction(str(current)):
            try:
                _validate_symlink_loop_and_traversal(current)
                target = _get_final_path_normalized(current)
                if not target.is_relative_to(root_anchor):
                    raise UnsafePathError(f"Escape inseguro detectado: {current}", SafetyValidationErrorCode.OUT_OF_BOUNDS, SafetyValidationCategory.INTEGRITY)
            except (OSError, PermissionError, AttributeError):
                continue

def _validate_file_operations_security(ctx: PathContext, allow_sensitive: bool, base: Optional[Path]) -> None:
    """Orquesta las validaciones de seguridad finales."""
    if not ctx.path.exists() and not _is_system_directory_junction(str(ctx.path)):
         raise UnsafePathError("Archivo eliminado por otro proceso.", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.INTEGRITY)

    parent = ctx.path.parent
    if parent.exists() and not os.access(parent, os.W_OK):
        raise UnsafePathError("Directorio contenedor sin permisos de escritura.", SafetyValidationErrorCode.WRITE_ACCESS_DENIED, SafetyValidationCategory.PERMISSION)
    
    _validate_access_permissions(ctx.path)
    
    try:
        sd = ctx.guard.get_descriptor()
        if not sd: raise UnsafePathError("Falla al recuperar descriptor.", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.INTEGRITY)

        state = SafetyState(
            path=ctx.path,
            descriptor=sd,
            stat_result=_get_path_stat_robust(ctx.path),
            file_id=_get_file_id(ctx.path_str)
        )
        if os.name == 'nt': _validate_ntfs_reparse_redirection(ctx.path, base)
        _check_file_integrity(state)
    except (OSError, PermissionError, UnsafePathError, AttributeError, TypeError, ValueError):
        raise
    except Exception as e:
        raise UnsafePathError(f"Validación de seguridad fallida: {e}", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.INTEGRITY)

def ensure_safe_to_modify(path: PathLike, *, allow_sensitive: bool = False, base_dir: Optional[PathLike] = None) -> Path:
    """
    Valida la integridad de la ruta y levanta un error si hay riesgo.
    Úsese antes de cualquier operación destructiva.
    """
    if path is None:
        raise UnsafePathError("Ruta nula recibida.", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.STRUCTURE)
    
    result = _execute_safety_pipeline(path, allow_sensitive=allow_sensitive, base_dir=base_dir)
    if not result.is_valid:
        if result.error:
            raise result.error
        raise UnsafePathError("Error de validación desconocido.", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.INTEGRITY)
    return Path(path)

def _get_high_level_validation_error(p: Path, allow_sensitive: bool) -> Optional[UnsafePathError]:
    """Evalúa reglas de alto nivel para determinar si la ruta es riesgosa."""
    if is_protected_path(str(p)):
        return UnsafePathError("Ruta de sistema bloqueada.", SafetyValidationErrorCode.PROTECTED_SYSTEM_PATH, SafetyValidationCategory.ENVIRONMENT)
    
    if len(p.parts) <= 1:
        return UnsafePathError("Operación raíz no permitida.", SafetyValidationErrorCode.ROOT_ACCESS, SafetyValidationCategory.ENVIRONMENT)

    # Validaciones proactivas adicionales
    attrs = _get_file_attrs(str(p))
    if attrs != INVALID_FILE_ATTRIBUTES:
        if attrs & Win32Attr.SYSTEM:
            return UnsafePathError("Archivo protegido por sistema.", SafetyValidationErrorCode.PROTECTED_SYSTEM_PATH, SafetyValidationCategory.ENVIRONMENT)
        if attrs & Win32Attr.READONLY:
            return UnsafePathError("Archivo de solo lectura.", SafetyValidationErrorCode.WRITE_ACCESS_DENIED, SafetyValidationCategory.ENVIRONMENT)

    if p.name.lower() in _KERNEL_PROTECTED_FILES:
        return UnsafePathError("Archivo crítico del sistema.", SafetyValidationErrorCode.PROTECTED_SYSTEM_PATH, SafetyValidationCategory.ENVIRONMENT)

    if not allow_sensitive and is_sensitive_file(p):
        return UnsafePathError("Extensión de archivo bloqueada.", SafetyValidationErrorCode.SENSITIVE_EXTENSIONS, SafetyValidationCategory.ENVIRONMENT)
    
    return None

def _is_restricted_drive_type(p: Path) -> bool:
    """Valida restricciones de tipo de volumen."""
    if os.name != 'nt': return False
    drive_type = _get_drive_type(str(p.anchor))
    return drive_type in (DRIVE_REMOVABLE, DRIVE_REMOTE)

def _validate_high_level_constraints(p: Path, allow_sensitive: bool) -> Optional[PathValidationResult]:
    """Evalúa reglas de alto nivel para abortado temprano."""
    err = _get_high_level_validation_error(p, allow_sensitive)
    if err: return PathValidationResult(False, err)

    if _is_volume_busy_or_invalid(str(p)):
        return PathValidationResult(False, UnsafePathError("Volumen inaccesible.", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.ENVIRONMENT))

    if any(_BIDI_CONTROL_PATTERN.search(part) for part in p.parts):
        return PathValidationResult(False, UnsafePathError("Ofuscación detectada en directorio.", SafetyValidationErrorCode.INVALID_CHARS, SafetyValidationCategory.ENVIRONMENT))

    if os.name == 'nt':
        if p.name.lower() in _KERNEL_BLOCKED_FILES:
             return PathValidationResult(False, UnsafePathError("Modificación de archivos de sistema crítico denegada.", SafetyValidationErrorCode.KERNEL_LOCKED_FILE, SafetyValidationCategory.ENVIRONMENT))

        if _is_restricted_drive_type(p):
            return PathValidationResult(False, UnsafePathError("Unidad extraíble o remota denegada.", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.ENVIRONMENT) )
        if _is_volume_shadow_copy(str(p)):
            return PathValidationResult(False, UnsafePathError("Modificación en VSS denegada.", SafetyValidationErrorCode.VOLUME_SHADOW_COPY, SafetyValidationCategory.ENVIRONMENT))
            
    return None

def _check_initial_syntax(path_str: str) -> Optional[PathValidationResult]:
    """Valida la sintaxis elemental antes de cualquier operación de I/O."""
    if path_str.startswith(("//", "\\\\")) and not _is_unc_path(path_str):
        return PathValidationResult(False, UnsafePathError("Ruta mal formada.", SafetyValidationErrorCode.INVALID_CHARS, SafetyValidationErrorCode.STRUCTURE))
    if _has_invalid_chars(path_str):
        return PathValidationResult(False, UnsafePathError("Caracteres prohibidos o secuencia de ofuscación detectada.", SafetyValidationErrorCode.INVALID_CHARS, SafetyValidationCategory.STRUCTURE))
    if _get_from_cache(f"struct_{path_str}"):
        return PathValidationResult(True)
    return None

def _execute_safety_pipeline(path: PathLike, *, allow_sensitive: bool = False, base_dir: Optional[PathLike] = None) -> PathValidationResult:
    """Implementa el flujo secuencial de validación de seguridad."""
    if path is None:
        return PathValidationResult(False, UnsafePathError("Ruta nula.", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.STRUCTURE))
    
    try:
        path_str: str = str(path).strip()
        syntax_res = _check_initial_syntax(path_str)
        if syntax_res: return syntax_res
        
        p: Path = normalize(path_str)
        hl_res = _validate_high_level_constraints(p, allow_sensitive)
        if hl_res: return hl_res
        
        ctx = PathContext(p, str(p), SafetyGuard(p))
        if _is_kernel_managed(ctx.path_str):
            return PathValidationResult(False, UnsafePathError("Archivo crítico del sistema.", SafetyValidationErrorCode.KERNEL_LOCKED_FILE, SafetyValidationCategory.PERMISSION))
        
        _validate_path_components(p)
        _validate_structural_safety(p, ctx.path_str)
        _validate_boundary_conditions(p, base_dir)
        _validate_preconditions(ctx)
        
        if p.exists():
            base = _normalize_resolved(str(base_dir)) if base_dir else None
            _validate_file_operations_security(ctx, allow_sensitive, base)
        elif not p.parent.exists():
             return PathValidationResult(True)
        elif not os.access(p.parent, os.W_OK):
            return PathValidationResult(False, UnsafePathError("Contenedor sin permisos.", SafetyValidationErrorCode.WRITE_ACCESS_DENIED, SafetyValidationCategory.PERMISSION))
        
        _set_cache(f"struct_{path_str}", True)
        return PathValidationResult(True)
        
    except UnsafePathError as e:
        return PathValidationResult(False, e)
    except (OSError, PermissionError, AttributeError, TypeError, ValueError) as e:
        win_err = getattr(e, 'winerror', 0)
        if win_err == ERROR_WRITE_PROTECT:
             return PathValidationResult(False, UnsafePathError("Volumen protegido contra escritura.", SafetyValidationErrorCode.VOLUME_READ_ONLY, SafetyValidationCategory.ENVIRONMENT))
        return PathValidationResult(False, UnsafePathError(f"Fallo de acceso a disco: {e}", SafetyValidationErrorCode.IO_ERROR, SafetyValidationCategory.INTEGRITY))
    except Exception as e:
        return PathValidationResult(False, UnsafePathError(f"Error inesperado en pipeline: {e}", SafetyValidationErrorCode.GENERIC, SafetyValidationCategory.INTEGRITY))

def is_safe_to_modify(path: PathLike, *, allow_sensitive: bool = False, base_dir: Optional[PathLike] = None) -> bool:
    """Predicado seguro: retorna bool para usar en bucles."""
    if path is None: return False
    return _execute_safety_pipeline(path, allow_sensitive=allow_sensitive, base_dir=base_dir).is_valid

def filter_safe_paths(paths: Iterable[PathLike], *, allow_sensitive: bool = False, base_dir: Optional[PathLike] = None) -> list[Path]:
    """Filtra lista de rutas retornando solo las seguras."""
    results: list[Path] = []
    if paths is None: return results
    for p in paths:
        if p is not None and is_safe_to_modify(p, allow_sensitive=allow_sensitive, base_dir=base_dir):
            results.append(Path(p))
    return results

def describe_protection(path: PathLike) -> str:
    """Retorna una descripción legible del riesgo asociado a una ruta."""
    if path is None: return "Ruta nula."
    try:
        p = normalize(path)
        guard = SafetyGuard(p)
    except (UnsafePathError, TypeError, ValueError, AttributeError): return "Ruta mal formada."
    
    if _is_unc_path(guard.path_str): return f"'{guard.path_str}' ruta de red."
    if _is_device_file(p): return f"'{guard.path_str}' es dispositivo."
    if is_drive_root(p): return f"'{p}' es raíz de unidad."
    if is_protected_path(str(p)): return f"'{p}' protegida por sistema."
    
    try:
        if p.exists():
            sd = guard.get_descriptor()
            if not sd: return f"'{p}' inaccesible."
            diagnostics = {
                "enlace simbólico": p.is_symlink(),
                "punto de reparse": sd.is_reparse,
                "punto de montaje": os.path.ismount(p),
                "unidad virtual": _is_virtual_drive(guard.path_str),
                "solo lectura": sd.is_readonly or _is_readonly(guard.path_str),
                "volumen solo lectura": _is_volume_readonly(guard.path_str),
                "volumen extraíble": _is_volume_removable_media(guard.path_str),
                "volumen cifrado": _is_volume_compressed_or_encrypted(guard.path_str),
                "archivo en uso": sd.is_in_use,
                "offline/nube": sd.has_flag(Win32Attr.OFFLINE),
                "oculto/sistema": sd.is_protected_system,
                "contiene ADS": _has_alternate_data_stream(p.name),
                "volumen VSS": _is_volume_shadow_copy(guard.path_str)
            }
            for reason, is_active in diagnostics.items():
                if is_active: return f"'{p}' es {reason}."
            if p.is_file() and p.stat().st_size == 0: return f"'{p}' archivo vacío crítico."
    except (OSError, FileNotFoundError, AttributeError): pass
    
    if is_sensitive_file(p): return f"'{p.name}' extensión sensible."
    return f"'{p}' es candidata a modificación."
