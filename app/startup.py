"""
startup.py — inventario de programas que arrancan con Windows.

SOLO LECTURA: lista lo que arranca con el sistema y estima su impacto, pero
**no deshabilita ni borra nada**. Tocar las claves de arranque del registro
de forma administrativa es una de las maneras más rápidas de dejar una PC en
mal estado, así que acá se reporta y se explica; deshabilitar queda para el
Administrador de tareas de Windows, que además guarda respaldo.

Los datos salen de dos lugares:
  1. Las carpetas "Inicio" (del usuario y del sistema).
  2. Las claves Run del registro, leídas vía PowerShell.

El parseo está separado de la lectura (`parse_registry_csv`) para poder
testearlo en CI sobre Linux, sin registro de Windows.
"""

from __future__ import annotations
import os
import subprocess
import csv
import io
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Iterable, Optional, Iterator, List, Tuple, Dict, Set, TypeAlias, Sequence
)
from safety import is_protected_path, is_safe_to_modify

# Type aliases para mejorar la legibilidad de las firmas de funciones
StartupEntries: TypeAlias = List["StartupEntry"]
RegistryKeySet: TypeAlias = Iterable[str]
EntryCache: TypeAlias = Dict[str, bool]

__all__ = [
    "StartupEntry",
    "REGISTRY_RUN_KEYS",
    "startup_folders",
    "entries_from_folders",
    "parse_registry_csv",
    "entries_from_registry",
    "list_startup_entries",
    "estimate_impact",
    "summarize",
    "HOW_TO_DISABLE",
]

# --- Configuración de rutas y límites operativos ---

# Rutas del registro donde se definen las tareas que inician con el sistema.
REGISTRY_RUN_KEYS: Tuple[str, ...] = (
    r"HKCU:\Software\Microsoft\Windows\CurrentVersion\Run",
    r"HKLM:\Software\Microsoft\Windows\CurrentVersion\Run",
    r"HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run",
)

VALID_RUN_KEYS: Set[str] = set(REGISTRY_RUN_KEYS)

# Extensiones estándar que identifican procesos ejecutables en Windows.
EXECUTABLE_EXTS: Set[str] = {'.exe', '.bat', '.cmd', '.scr', '.lnk'}

# Caracteres que podrían utilizarse para el escape de comandos o inyección shell.
SUSPICIOUS_CHARS: str = '<>|?*\0&;%^$'

# Nombres de dispositivos reservados por Windows que causan errores al intentar accederlos como archivos.
RESERVED_DEVICE_NAMES: Set[str] = {"CON", "PRN", "AUX", "NUL", "COM1", "LPT1", "COM2", "COM3", "COM4", "LPT2", "LPT3"}

# Límites de longitud de ruta según estándares de la API de Windows.
MAX_PATH_LIMIT: int = 260
MAX_PATH_PART_LIMIT: int = 64
MIN_PRINTABLE_ASCII: int = 32

# --- Cachés globales para optimización de I/O ---
_FILE_EXISTS_CACHE: EntryCache = {}
_COMMAND_RESOLUTION_CACHE: Dict[str, str] = {}
_RESOLVED_PATH_CACHE: Dict[str, str] = {}
_FULL_SCAN_CACHE: Optional[StartupEntries] = None
_FOLDERS_CACHE: Optional[List[Path]] = None
_PATH_VALIDATION_CACHE: EntryCache = {}
_FOLDER_SCAN_PROCESS_CACHE: EntryCache = {}
_REGISTRY_PATH_VALIDATION_CACHE: EntryCache = {}
_EXECUTABLE_VALIDATION_CACHE: Dict[str, bool] = {}
_SUSPICIOUS_PATH_CACHE: EntryCache = {}
_EXCLUDED_PATH_CACHE: Set[str] = set()
_NORM_PATH_CACHE: Dict[str, str] = {}

HOW_TO_DISABLE: str = (
    "Para deshabilitar un programa de inicio, usá el Administrador de tareas "
    "de Windows (Ctrl+Shift+Esc) → pestaña 'Inicio'. Esta app no modifica el "
    "registro de arranque a propósito por seguridad."
)


def _safe_path_factory(path_str: str) -> Optional[Path]:
    """
    Intenta instanciar un objeto Path de forma segura.
    Captura excepciones de sistema comunes ante strings inválidos o demasiado largos.
    """
    try:
        if not isinstance(path_str, str) or not path_str or len(path_str) > 32767: return None
        return Path(path_str)
    except (ValueError, TypeError, OSError):
        return None


@dataclass
class StartupEntry:
    """
    Representa un programa encontrado en las ubicaciones de inicio de Windows.
    Gestiona la validación de seguridad de rutas y resolución de ejecutables.
    """
    __slots__ = ("name", "command", "source", "_exec_cache", "_initialized", "_norm_key")
    
    name: str
    command: str
    source: str
    
    def __post_init__(self) -> None:
        self._exec_cache: str = ""
        self._initialized: bool = False
        # Normalizamos la ruta del comando al instanciar para búsquedas O(1) rápidas
        cmd_clean = self.command.strip(' "')
        if cmd_clean not in _NORM_PATH_CACHE:
            _NORM_PATH_CACHE[cmd_clean] = os.path.normcase(os.path.normpath(cmd_clean))
        self._norm_key: str = _NORM_PATH_CACHE[cmd_clean]

    def _is_path_well_formed(self, path_str: str) -> bool:
        """
        Valida restricciones de sintaxis en rutas de comandos para mitigar 
        riesgos de desbordamiento o ejecución de comandos inesperados.
        """
        if not isinstance(path_str, str) or not path_str or len(path_str) > MAX_PATH_LIMIT:
            return False
        # Bloqueo adicional contra caracteres de control y secuencias de escape no deseadas
        if any(ord(c) < MIN_PRINTABLE_ASCII for c in path_str) or "\0" in path_str:
            return False
        if any(c in path_str for c in SUSPICIOUS_CHARS) or any(c in path_str for c in "!()[]{}"):
            return False
        if ":" in path_str and (len(path_str) < 2 or path_str[1] != ":"):
            return False
        if path_str.startswith(("..", ".")):
            return False
        return True

    def _is_path_safe(self, path_str: str) -> bool:
        """Determina si la ruta está libre de nombres reservados del sistema."""
        if not self._is_path_well_formed(path_str):
            return False
        if path_str.upper() in RESERVED_DEVICE_NAMES:
            return False
        return True

    @property
    def is_valid(self) -> bool:
        """Verifica la integridad sintáctica básica del comando de inicio."""
        if not isinstance(self.command, str):
            return False
        return self._is_path_safe(self.command.strip())

    def _is_reserved_device_name(self, path_raw: str) -> bool:
        """
        Detecta rutas que apuntan a dispositivos del kernel (ej. NUL, COM1)
        que podrían bloquear hilos de ejecución durante el acceso a I/O.
        """
        if not isinstance(path_raw, str) or "\0" in path_raw:
            return True
        try:
            path_upper: str = path_raw.upper()
            if path_upper.startswith(("\\\\.\\", "\\\\?\\")):
                return True
            p = _safe_path_factory(path_raw)
            if not p: return True
            return p.stem.upper() in RESERVED_DEVICE_NAMES
        except (ValueError, TypeError, AttributeError, OSError):
            return True

    def _is_path_suspicious(self, path_raw: str) -> bool:
        """
        Identifica patrones de 'path traversal' o rutas UNC externas que violarían 
        el principio de aislamiento local de la aplicación.
        """
        if path_raw in _SUSPICIOUS_PATH_CACHE: return _SUSPICIOUS_PATH_CACHE[path_raw]
        
        if not isinstance(path_raw, str) or "\0" in path_raw:
            _SUSPICIOUS_PATH_CACHE[path_raw] = True
            return True
        if ".." in path_raw or path_raw.startswith(r"\\"):
            _SUSPICIOUS_PATH_CACHE[path_raw] = True
            return True
        result: bool = any(c in path_raw for c in SUSPICIOUS_CHARS)
        _SUSPICIOUS_PATH_CACHE[path_raw] = result
        return result

    def _is_file_accessible(self, path: Path) -> bool:
        """
        Confirma que la ruta es un archivo accesible real y no un enlace simbólico,
        minimizando riesgos de redirección de ejecución mediante symlinks.
        """
        p_str = str(path)
        if p_str in _PATH_VALIDATION_CACHE: return _PATH_VALIDATION_CACHE[p_str]
        
        try:
            if not path.is_absolute() or str(path).startswith(r"\\"):
                _PATH_VALIDATION_CACHE[p_str] = False
                return False
            # Verificación física previa para evitar errores de sistema con rutas muertas
            if not os.path.exists(path) or path.is_dir():
                _PATH_VALIDATION_CACHE[p_str] = False
                return False
            st = path.stat()
            res = (
                not path.is_symlink() and
                os.access(path, os.R_OK) and
                st.st_size >= 0
            )
            _PATH_VALIDATION_CACHE[p_str] = res
            return res
        except (OSError, PermissionError, ValueError, RuntimeError):
            _PATH_VALIDATION_CACHE[p_str] = False
            return False

    def _is_valid_executable(self, path: Path) -> bool:
        """
        Verifica si el ejecutable cumple con las políticas de seguridad (is_protected_path)
        y pertenece a nuestra lista de extensiones legítimas.
        """
        p_str: str = str(path)
        if p_str in _EXECUTABLE_VALIDATION_CACHE:
            return _EXECUTABLE_VALIDATION_CACHE[p_str]
        if p_str in _EXCLUDED_PATH_CACHE:
            return False

        try:
            if not self._is_file_accessible(path):
                _EXECUTABLE_VALIDATION_CACHE[p_str] = False
                return False
            
            if is_protected_path(path):
                _EXCLUDED_PATH_CACHE.add(p_str)
                _EXECUTABLE_VALIDATION_CACHE[p_str] = False
                return False
                
            resolved: Path = path.resolve(strict=False)
            if ".." in str(resolved) or not resolved.is_file() or resolved.suffix.lower() not in EXECUTABLE_EXTS:
                _EXECUTABLE_VALIDATION_CACHE[p_str] = False
                return False
            
            if resolved.parts and resolved.parts[0].startswith(r"\\"):
                _EXECUTABLE_VALIDATION_CACHE[p_str] = False
                return False
                
            _RESOLVED_PATH_CACHE[p_str] = str(resolved)
            _EXECUTABLE_VALIDATION_CACHE[p_str] = True
            return True
        except (OSError, PermissionError, ValueError, RuntimeError, TypeError):
            _EXECUTABLE_VALIDATION_CACHE[p_str] = False
            return False

    def _sanitize_command(self, raw_command: str) -> str:
        """Limpia caracteres de control no imprimibles presentes en comandos."""
        if not isinstance(raw_command, str):
            return ""
        return "".join(c for c in raw_command.strip() if ord(c) >= MIN_PRINTABLE_ASCII)

    def _extract_quoted_path(self, raw_cmd: str) -> str:
        """
        Parses paths enclosed in quotes. Valida la integridad de la ruta extraída 
        contra caracteres maliciosos antes de procesar el objeto Path.
        """
        if not isinstance(raw_cmd, str) or len(raw_cmd) < 3 or not raw_cmd.startswith('"'):
            return ""
        
        try:
            end_quote: int = raw_cmd.find('"', 1)
            if end_quote == -1:
                return ""
                
            path_str: str = raw_cmd[1:end_quote].strip()
            if not path_str or self._is_path_suspicious(path_str):
                return ""
            if self._is_reserved_device_name(path_str) or len(path_str) > MAX_PATH_LIMIT:
                return ""
                
            path_obj = _safe_path_factory(path_str)
            if not path_obj or not path_obj.name or path_obj.parent == path_obj:
                return ""
            
            if not _is_safe_path_structure(path_obj):
                return ""

            if path_str in _EXCLUDED_PATH_CACHE or is_protected_path(path_obj):
                _EXCLUDED_PATH_CACHE.add(path_str)
                return ""

            if not path_obj.parts or path_obj.is_symlink():
                return ""
            return str(path_obj)
        except (OSError, ValueError, RuntimeError, TypeError, PermissionError, AttributeError):
            return ""

    def _validate_file_access(self, p: Path) -> bool:
        """
        Valida el acceso a un archivo usando el cache `_PATH_VALIDATION_CACHE` 
        para evitar sobrecarga de `os.access`.
        """
        p_str: str = str(p)
        if p_str in _PATH_VALIDATION_CACHE:
            return _PATH_VALIDATION_CACHE[p_str]
        if p_str in _EXCLUDED_PATH_CACHE:
            return False
            
        try:
            if is_protected_path(p):
                _EXCLUDED_PATH_CACHE.add(p_str)
                return False
            is_valid: bool = (
                not p.is_symlink() and
                os.access(p, os.R_OK) and
                self._is_valid_executable(p)
            )
            _PATH_VALIDATION_CACHE[p_str] = is_valid
            return is_valid
        except (OSError, PermissionError, RuntimeError):
            _PATH_VALIDATION_CACHE[p_str] = False
            return False

    def _check_structural_integrity(self, p: Path) -> bool:
        """Verifica la seguridad estructural de una ruta mediante validaciones de aislamiento."""
        return _is_safe_path_structure(p)

    def _resolve_and_cache_path(self, path_raw: str) -> str:
        """
        Canoniza rutas, valida su integridad y resuelve la ruta absoluta, 
        asegurando que el proceso de resolución no abandone el sistema de archivos local.
        """
        if path_raw in _RESOLVED_PATH_CACHE: return _RESOLVED_PATH_CACHE[path_raw]
        if not self._is_path_well_formed(path_raw) or self._is_path_suspicious(path_raw):
            return ""
        if self._is_reserved_device_name(path_raw):
            return ""
            
        try:
            norm: str = os.path.normpath(path_raw)
            if len(norm) > MAX_PATH_LIMIT: return ""
            p = _safe_path_factory(norm)
            
            if not p or not p.is_absolute() or not p.anchor or not _is_safe_path_structure(p):
                _FILE_EXISTS_CACHE[path_raw] = False
                return ""
            
            resolved: Path = p.resolve(strict=False)
            if not resolved or not _is_safe_path_structure(resolved):
                return ""

            if not self._validate_file_access(resolved):
                _FILE_EXISTS_CACHE[path_raw] = False
                return path_raw
            
            _RESOLVED_PATH_CACHE[path_raw] = str(resolved)
            _FILE_EXISTS_CACHE[str(resolved)] = True
            return str(resolved)
        except (OSError, PermissionError, FileNotFoundError, RuntimeError, ValueError, TypeError, AttributeError):
            _FILE_EXISTS_CACHE[path_raw] = False
            return ""

    def _resolve_path_from_command(self, cmd_line: str) -> str:
        """
        Analiza una línea de comando, separando el ejecutable de sus argumentos 
        para normalizar rutas con o sin espacios.
        """
        if not cmd_line or cmd_line in _COMMAND_RESOLUTION_CACHE:
            return _COMMAND_RESOLUTION_CACHE.get(cmd_line, "")
        
        result: str = ""
        try:
            if self._is_reserved_device_name(cmd_line):
                return ""
                
            if cmd_line.startswith('"'):
                result = self._extract_quoted_path(cmd_line)
            else:
                parts: List[str] = cmd_line.split(None, 1)
                # Validar la existencia de elementos antes de procesar
                if parts and isinstance(parts[0], str) and ("\\" in parts[0] or "/" in parts[0]):
                    result = self._resolve_and_cache_path(parts[0])
        except (AttributeError, ValueError, IndexError, OSError, TypeError):
            result = ""
        
        _COMMAND_RESOLUTION_CACHE[cmd_line] = result
        return result
    
    def _initialize_executable(self) -> None:
        """Carga perezosa del ejecutable para minimizar impacto en rendimiento."""
        try:
            if isinstance(self.command, str):
                cmd: str = self._sanitize_command(self.command)
                self._exec_cache = self._resolve_path_from_command(cmd) if cmd else ""
            else:
                self._exec_cache = ""
        except (OSError, PermissionError, RuntimeError, Exception):
            # Ante errores de acceso al sistema (ej. dispositivo bloqueado o ruta corrupta)
            # garantizamos un estado limpio
            self._exec_cache = ""
        finally:
            self._initialized = True
        
    @property
    def executable(self) -> str:
        """Devuelve la ruta absoluta del ejecutable, calculada bajo demanda."""
        if not self._initialized:
            self._initialize_executable()
        return self._exec_cache


def _is_safe_path_structure(p: Path) -> bool:
    """Valida la integridad de la ruta prohibiendo enlaces simbólicos y rutas de red (UNC)."""
    try:
        if not isinstance(p, Path): return False
        # Verificación de reparse point mediante lstat (posix) o atributos de Windows
        if p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction()):
            return False
        p_str: str = str(p)
        if ".." in p_str or p_str.startswith(r"\\"):
            return False
        if len(p.parts) > MAX_PATH_PART_LIMIT:
            return False
        return True
    except (ValueError, AttributeError, OSError):
        return False


def startup_folders() -> List[Path]:
    """Recupera las rutas de los directorios de inicio del entorno Windows."""
    global _FOLDERS_CACHE
    if _FOLDERS_CACHE is not None:
        return _FOLDERS_CACHE

    if os.name != "nt":
        return []
    candidates: List[Path] = []
    appdata: Optional[str] = os.environ.get("APPDATA")
    programdata: Optional[str] = os.environ.get("ProgramData")
    try:
        if appdata:
            c = _safe_path_factory(appdata)
            if c: candidates.append(c / r"Microsoft\Windows\Start Menu\Programs\Startup")
        if programdata:
            c = _safe_path_factory(programdata)
            if c: candidates.append(c / r"Microsoft\Windows\Start Menu\Programs\Startup")
    except (ValueError, TypeError, OSError):
        pass
    
    valid_folders: List[Path] = []
    seen_paths: Set[str] = set()
    for c in candidates:
        try:
            # Filtrado preventivo antes de acceder al disco
            if c and c.is_dir() and not c.is_symlink() and not is_protected_path(c):
                resolved_str: str = os.path.normpath(str(c))
                if resolved_str not in seen_paths:
                    seen_paths.add(resolved_str)
                    valid_folders.append(c)
        except (OSError, RuntimeError, PermissionError):
            continue
    _FOLDERS_CACHE = valid_folders
    return valid_folders


def _process_folder_entry(entry: os.DirEntry) -> Optional[StartupEntry]:
    """
    Transforma una entrada de directorio en StartupEntry tras validar seguridad.
    Retorna None si el elemento es inseguro, no es un ejecutable o está protegido.
    """
    if not entry or entry.path in _FOLDER_SCAN_PROCESS_CACHE: 
        return None
    
    try:
        is_file = entry.is_file()
        is_sym = entry.is_symlink()
        name_upper = entry.name.upper()
        
        if not is_file or is_sym:
            _FOLDER_SCAN_PROCESS_CACHE[entry.path] = False
            return None
            
        if name_upper in RESERVED_DEVICE_NAMES:
            _FOLDER_SCAN_PROCESS_CACHE[entry.path] = False
            return None

        _, ext = os.path.splitext(entry.name)
        if not ext or ext.lower() not in EXECUTABLE_EXTS:
            _FOLDER_SCAN_PROCESS_CACHE[entry.path] = False
            return None
            
        path_obj: Optional[Path] = _safe_path_factory(entry.path)
        if not path_obj or not is_safe_to_modify(path_obj) or not _is_safe_path_structure(path_obj):
            _FOLDER_SCAN_PROCESS_CACHE[entry.path] = False
            return None
            
        _FOLDER_SCAN_PROCESS_CACHE[entry.path] = True
        return StartupEntry(name=path_obj.stem, command=entry.path, source="carpeta")
    except (OSError, PermissionError, ValueError, TypeError, AttributeError):
        return None


def entries_from_folders(folders: Optional[Iterable[Path]] = None) -> StartupEntries:
    """Escanea carpetas de inicio identificando ejecutables permitidos."""
    scan_folders = folders if folders is not None else startup_folders()
    results: StartupEntries = []
    
    for folder in scan_folders:
        try:
            # El filtrado preventivo en startup_folders garantiza que solo escaneamos carpetas permitidas
            with os.scandir(folder) as it:
                for entry in it:
                    processed: Optional[StartupEntry] = _process_folder_entry(entry)
                    if processed:
                        results.append(processed)
        except (OSError, PermissionError):
            continue
    return results


def _is_path_syntax_safe(path_str: str) -> bool:
    """Valida la sintaxis básica de una ruta para asegurar su compatibilidad local."""
    if not isinstance(path_str, str): return False
    clean_path: str = path_str.strip(' "')
    if not clean_path or "\0" in clean_path or ("\\" not in clean_path and "/" not in clean_path):
        return False
    if len(clean_path) > MAX_PATH_LIMIT or ".." in clean_path or any(c in clean_path for c in SUSPICIOUS_CHARS):
        return False
    if clean_path.startswith((r"\\", r"//")):
        return False
    return True


def _is_valid_registry_path(path_str: str) -> bool:
    """Verifica si una ruta proveniente del registro del sistema es segura."""
    if path_str in _REGISTRY_PATH_VALIDATION_CACHE: return _REGISTRY_PATH_VALIDATION_CACHE[path_str]
    
    if not isinstance(path_str, str) or not _is_path_syntax_safe(path_str): return False
    # Filtro adicional de seguridad defensiva: bloquear caracteres de control de shell
    if any(c in path_str for c in "&|><^!{}[]"): return False
    
    if path_str in _EXCLUDED_PATH_CACHE: return False
        
    try:
        clean_str: str = path_str.strip(' "')
        if any(c in clean_str for c in SUSPICIOUS_CHARS):
            _REGISTRY_PATH_VALIDATION_CACHE[path_str] = False
            return False
        if clean_str.startswith(("\\\\.\\", "\\\\?\\")):
            _REGISTRY_PATH_VALIDATION_CACHE[path_str] = False
            return False
            
        target = _safe_path_factory(clean_str)
        if not target or target.stem.upper() in RESERVED_DEVICE_NAMES:
            _REGISTRY_PATH_VALIDATION_CACHE[path_str] = False
            return False
        
        # Saltamos resolve() y chequeos complejos si ya sabemos que es seguro o protegido
        if is_protected_path(target) or not _is_safe_path_structure(target):
            _EXCLUDED_PATH_CACHE.add(path_str)
            _REGISTRY_PATH_VALIDATION_CACHE[path_str] = False
            return False
        
        _REGISTRY_PATH_VALIDATION_CACHE[path_str] = True
        return True
    except (OSError, ValueError, RuntimeError, TypeError, AttributeError, PermissionError):
        _REGISTRY_PATH_VALIDATION_CACHE[path_str] = False
        return False


def _is_registry_entry_safe(name: str, command: str, seen: Set[str]) -> bool:
    """Filtro de seguridad para nombres y comandos de registro antes de su procesamiento."""
    if not isinstance(name, str) or not isinstance(command, str): return False
    
    clean_name, clean_cmd = name.strip(), command.strip()
    cmd_key = clean_cmd.strip(' "')
    if cmd_key not in _NORM_PATH_CACHE:
        _NORM_PATH_CACHE[cmd_key] = os.path.normcase(os.path.normpath(cmd_key))
        
    if not clean_name or not clean_cmd or _NORM_PATH_CACHE[cmd_key] in seen: return False
    # Bloqueo estricto contra caracteres de inyección de comandos
    if any(c in clean_cmd for c in SUSPICIOUS_CHARS + "&|><^!{}[]"): return False
    if len(clean_cmd) > MAX_PATH_LIMIT or any(ord(c) < MIN_PRINTABLE_ASCII for c in clean_cmd) or "\0" in clean_cmd: return False
    
    return _is_valid_registry_path(clean_cmd)


def parse_registry_csv(csv_text: str, source: str = "registro", seen_commands: Optional[Set[str]] = None) -> StartupEntries:
    """Parses la salida de PowerShell a una lista de objetos StartupEntry validados."""
    if not isinstance(csv_text, str) or not csv_text.strip(): return []
        
    parsed_entries: StartupEntries = []
    seen = seen_commands if seen_commands is not None else set()
    
    try:
        f: io.StringIO = io.StringIO(csv_text.strip())
        reader: csv.DictReader = csv.DictReader(f)
        
        # Validar la estructura del CSV antes de operar
        if reader.fieldnames is None or not {"Name", "Value"}.issubset(set(reader.fieldnames)): 
            return []
        
        for row in reader:
            if not isinstance(row, dict): continue
            
            raw_name = row.get("Name")
            raw_cmd = row.get("Value")
            
            # Validación estricta para asegurar contenido válido antes de proceder
            if not isinstance(raw_name, str) or not isinstance(raw_cmd, str):
                continue
            
            clean_name, clean_cmd = raw_name.strip(), raw_cmd.strip()
            if not clean_name or not clean_cmd:
                continue

            # Bloqueo adicional de caracteres de control invisibles en el comando procesado
            if any(ord(c) < MIN_PRINTABLE_ASCII for c in clean_cmd) or len(clean_cmd) > MAX_PATH_LIMIT:
                continue
                
            if _is_registry_entry_safe(clean_name, clean_cmd, seen):
                entry = StartupEntry(name=clean_name, command=clean_cmd, source=source)
                seen.add(entry._norm_key)
                parsed_entries.append(entry)
                
    except (csv.Error, ValueError, TypeError, AttributeError, OSError):
        return []
    return parsed_entries


def entries_from_registry(keys: RegistryKeySet = REGISTRY_RUN_KEYS, seen_commands: Optional[Set[str]] = None) -> StartupEntries:
    """Consulta claves del registro vía PowerShell, manteniendo un entorno seguro."""
    if os.name != "nt": return []
    
    safe_keys = [k for k in keys if k in VALID_RUN_KEYS]
    if not safe_keys:
        return []
    
    keys_formatted = ", ".join([f"'{k}'" for k in safe_keys])
    powershell_script = f"""
    $ErrorActionPreference = 'SilentlyContinue'
    try {{
        foreach ($path in @({keys_formatted})) {{
            $item = Get-ItemProperty -LiteralPath $path -ErrorAction SilentlyContinue
            if ($item) {{
                $item.PSObject.Properties | Where-Object {{ $_.Name -notmatch '^PS' -and $null -ne $_.Value }} | 
                Select-Object @{{Name='Name';Expression={{$_.Name}}}}, @{{Name='Value';Expression={{
                    $cmd = [string]$_.Value;
                    # Solo retorna si el comando no contiene caracteres de shell maliciosos
                    if ($cmd -match '[&|<>;\\^!{{}}\\[\\]]') {{ "" }} else {{ $cmd }}
                }}}}
            }}
        }} | ConvertTo-Csv -NoTypeInformation
    }} catch {{ }}
    """
    
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", powershell_script],
            capture_output=True, text=True, timeout=8, check=False
        )
        if proc and proc.returncode == 0 and proc.stdout:
            return parse_registry_csv(proc.stdout, seen_commands=seen_commands)
    except (subprocess.TimeoutExpired, OSError, Exception):
        pass
    return []


def list_startup_entries() -> StartupEntries:
    """Retorna el inventario consolidado de programas que arrancan con el sistema."""
    global _FULL_SCAN_CACHE
    if _FULL_SCAN_CACHE is not None: return _FULL_SCAN_CACHE

    seen_cmds: Set[str] = set()
    results: StartupEntries = []
    
    # Consolidamos el escaneo evitando repeticiones y optimizando accesos globales
    for entry in entries_from_folders():
        seen_cmds.add(entry._norm_key)
        results.append(entry)
            
    for entry in entries_from_registry(seen_commands=seen_cmds):
        results.append(entry)
            
    _FULL_SCAN_CACHE = results
    return _FULL_SCAN_CACHE


def estimate_impact(entries: Iterable[StartupEntry] | None) -> str:
    """Clasifica el impacto en el rendimiento según el volumen de carga al inicio."""
    count: int = 0
    if entries is not None:
        try:
            count = sum(1 for _ in entries)
        except (TypeError, AttributeError):
            count = 0
            
    if count <= 5: return "ok"
    if count <= 10: return "info"
    if count <= 18: return "warning"
    return "danger"


def summarize(entries: Optional[Sequence[StartupEntry]] = None) -> List[str]:
    """Genera un reporte legible del inventario para la interfaz de usuario."""
    entries_list: Sequence[StartupEntry] = entries if entries is not None else list_startup_entries()
    total_count: int = len(entries_list)
        
    lines: List[str] = [f"Programas que arrancan con el sistema: {total_count}"]
    impact_level: str = estimate_impact(entries_list)
    impact_messages: Dict[str, str] = {
        "ok": "Arranque liviano: no hay mucho para ganar acá.",
        "info": "Cantidad normal de programas al inicio.",
        "warning": "Bastantes programas al inicio; revisá si los usás todos.",
        "danger": "Muchos programas al inicio: es probable que el arranque sea lento.",
    }
    lines.append(impact_messages.get(impact_level, ""))
    lines.append("")
    for entry in entries_list:
        lines.append(f"  {entry.name:<28} [{entry.source}]")
        if entry.executable:
            lines.append(f"      {entry.executable}")
    if total_count > 0:
        lines.extend(["", HOW_TO_DISABLE])
    return lines
