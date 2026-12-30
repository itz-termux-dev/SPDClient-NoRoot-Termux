import os
import shlex
import signal
import subprocess
import sys
import time

MTK_CLI_SOURCE = r'''#!/usr/bin/env python3

import argparse
import bz2
import concurrent.futures
import gzip
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import lzma
import mmap
import os
from pathlib import Path
import re
import struct
import sys
import tarfile
import tempfile
import time
import warnings
import zipfile
import zlib
from collections import OrderedDict, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum, auto
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

try:
    import serial
    import serial.tools.list_ports
    SERIAL_AVAILABLE = True
except ImportError:
    serial = None
    SERIAL_AVAILABLE = False

try:
    import yaml
    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False
    warnings.warn("PyYAML not available - YAML batch files disabled")

try:
    import py7zr
    PY7ZR_AVAILABLE = True
except ImportError:
    PY7ZR_AVAILABLE = False

try:
    import rarfile
    RARFILE_AVAILABLE = True
except ImportError:
    RARFILE_AVAILABLE = False

try:
    import lz4.frame
    LZ4_AVAILABLE = True
except ImportError:
    LZ4_AVAILABLE = False

try:
    from tqdm import tqdm
    TQDM_AVAILABLE = True
except ImportError:
    TQDM_AVAILABLE = False

__version__ = "3.0-pro-noroot"
__author__ = "SPDTool Community + Termux NoRoot Port"
__license__ = "MIT"


class JSONFormatter(logging.Formatter):
    def format(self, record):
        log_data = {
            "timestamp": datetime.fromtimestamp(record.created).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "source": f"{record.filename}:{record.lineno}",
        }
        if hasattr(record, "device_id"):
            log_data["device"] = record.device_id
        if record.exc_info:
            log_data["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_data)


def setup_logging(
    level=logging.INFO,
    log_file: Optional[str] = None,
    json_format: bool = False,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 5,
) -> logging.Logger:
    logger = logging.getLogger("SPDTool")
    logger.setLevel(level)
    logger.handlers = []

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(level)
    if json_format:
        console.setFormatter(JSONFormatter())
    else:
        console.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
        )
    logger.addHandler(console)

    if log_file:
        file_handler = RotatingFileHandler(log_file, maxBytes=max_bytes, backupCount=backup_count)
        if json_format:
            file_handler.setFormatter(JSONFormatter())
        else:
            file_handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
            )
        logger.addHandler(file_handler)

    return logger


logger = setup_logging()


class SPDCommands(Enum):
    CMD_HANDSHAKE = 0xA0
    CMD_FDL1_LOAD = 0xA1
    CMD_FDL2_LOAD = 0xA2
    CMD_READ_FLASH = 0xB0
    CMD_WRITE_FLASH = 0xB1
    CMD_ERASE_FLASH = 0xB2
    CMD_GET_INFO = 0xB3
    CMD_GET_PARTITION_INFO = 0xB4
    CMD_READ_GPT = 0xB5
    CMD_GET_CHIP_ID = 0xB6
    CMD_SET_BAUDRATE = 0xB7
    CMD_RESET_DEVICE = 0xB8
    CMD_ACK = 0x5A
    CMD_NACK = 0xA5


class DeviceState(Enum):
    DISCONNECTED = auto()
    CONNECTED = auto()
    HANDSHAKE_DONE = auto()
    FDL1_LOADED = auto()
    FDL2_LOADED = auto()
    READY = auto()
    BUSY = auto()
    ERROR = auto()


class CompressionType(Enum):
    NONE = "none"
    GZIP = "gz"
    LZMA = "xz"
    BZ2 = "bz2"
    LZ4 = "lz4"


class PACFormat(Enum):
    ZIP = "zip"
    TAR = "tar"
    TAR_GZ = "tar.gz"
    TAR_BZ2 = "tar.bz2"
    TAR_XZ = "tar.xz"
    SEVENZ = "7z"
    RAR = "rar"
    SPD_CUSTOM = "spd"
    UNKNOWN = "unknown"


@dataclass
class DeviceProfile:
    name: str
    chip: str
    baudrate: int = 115200
    chunk_size: int = 0x4000
    timeout: float = 2.0
    fdl1_path: Optional[str] = None
    fdl2_path: Optional[str] = None
    pac_path: Optional[str] = None
    partitions: Optional[Dict] = None

    def to_dict(self) -> Dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict) -> "DeviceProfile":
        return cls(**data)


@dataclass
class PartitionInfo:
    name: str
    address: int
    size: int
    is_critical: bool = False
    is_readonly: bool = False
    description: str = ""
    filesystem: str = "raw"
    backup_recommended: bool = True
    uuid: str = ""
    type_guid: str = ""

    def to_dict(self) -> Dict:
        return {
            "name": self.name,
            "address": f"0x{self.address:08X}",
            "size": self.size,
            "size_mb": round(self.size / (1024 * 1024), 2),
            "is_critical": self.is_critical,
            "is_readonly": self.is_readonly,
            "description": self.description,
            "filesystem": self.filesystem,
            "backup_recommended": self.backup_recommended,
            "uuid": self.uuid,
        }


@dataclass
class OperationJournal:
    operation_id: str
    device_id: str
    operation_type: str
    start_time: str
    completed_chunks: Set[int] = field(default_factory=set)
    total_chunks: int = 0
    status: str = "running"
    metadata: Dict = field(default_factory=dict)

    def save(self, path: str):
        with open(path, "w") as f:
            data = asdict(self)
            data["completed_chunks"] = list(data["completed_chunks"])
            json.dump(data, f, indent=2)

    @classmethod
    def load(cls, path: str) -> "OperationJournal":
        with open(path, "r") as f:
            data = json.load(f)
            data["completed_chunks"] = set(data.get("completed_chunks", []))
            return cls(**data)


class Checksum:
    ALGORITHMS = {
        "md5": hashlib.md5,
        "sha1": hashlib.sha1,
        "sha256": hashlib.sha256,
        "crc32": lambda: None,
    }

    @classmethod
    def calculate(cls, filepath: str, algorithm: str = "sha256") -> str:
        if algorithm == "crc32":
            crc = 0
            with open(filepath, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    crc = zlib.crc32(chunk, crc)
            return f"{crc & 0xFFFFFFFF:08x}"

        hasher = cls.ALGORITHMS[algorithm]()
        with open(filepath, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                hasher.update(chunk)
        return hasher.hexdigest()

    @classmethod
    def verify(cls, filepath: str, expected: str, algorithm: str = "sha256") -> bool:
        return cls.calculate(filepath, algorithm).lower() == expected.lower()


class ArchiveExtractor:
    @staticmethod
    def detect_format(filepath: str) -> PACFormat:
        path = Path(filepath)
        if path.suffix.lower() == ".zip" or zipfile.is_zipfile(filepath):
            return PACFormat.ZIP
        if path.suffix.lower() == ".7z" and PY7ZR_AVAILABLE:
            return PACFormat.SEVENZ
        if path.suffix.lower() == ".rar" and RARFILE_AVAILABLE:
            return PACFormat.RAR
        if tarfile.is_tarfile(filepath):
            lower = path.name.lower()
            if ".tar.gz" in lower or ".tgz" in lower:
                return PACFormat.TAR_GZ
            if ".tar.bz2" in lower or ".tbz2" in lower:
                return PACFormat.TAR_BZ2
            if ".tar.xz" in lower or ".txz" in lower:
                return PACFormat.TAR_XZ
            return PACFormat.TAR
        try:
            with open(filepath, "rb") as f:
                header = f.read(16)
                if b"SPD" in header or b"PAC" in header:
                    return PACFormat.SPD_CUSTOM
        except Exception:
            pass
        return PACFormat.UNKNOWN

    @staticmethod
    def extract(archive: str, output: str, pattern: Optional[str] = None) -> Dict[str, str]:
        fmt = ArchiveExtractor.detect_format(archive)
        logger.info(f"Extracting {fmt.value} archive: {archive}")
        out_dir = Path(output)
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            if fmt == PACFormat.ZIP:
                return ArchiveExtractor._extract_zip(archive, out_dir, pattern)
            if fmt in (PACFormat.TAR, PACFormat.TAR_GZ, PACFormat.TAR_BZ2, PACFormat.TAR_XZ):
                return ArchiveExtractor._extract_tar(archive, out_dir, pattern)
            if fmt == PACFormat.SEVENZ and PY7ZR_AVAILABLE:
                return ArchiveExtractor._extract_7z(archive, out_dir, pattern)
            if fmt == PACFormat.RAR and RARFILE_AVAILABLE:
                return ArchiveExtractor._extract_rar(archive, out_dir, pattern)
            if fmt == PACFormat.SPD_CUSTOM:
                return ArchiveExtractor._extract_spd(archive, out_dir, pattern)
            logger.error(f"Unsupported format: {fmt.value}")
            return {}
        except Exception as e:
            logger.error(f"Extraction error: {e}")
            return {}

    @staticmethod
    def _record_extracted(files: Dict[str, str], name: str, extract_path: Path):
        basename = Path(name).name.lower()
        if "fdl1" in basename:
            files["fdl1"] = str(extract_path)
        elif "fdl2" in basename:
            files["fdl2"] = str(extract_path)
        else:
            files[basename] = str(extract_path)

    @staticmethod
    def _extract_zip(archive: str, out: Path, pattern) -> Dict[str, str]:
        files: Dict[str, str] = {}
        with zipfile.ZipFile(archive, "r") as zf:
            for name in zf.namelist():
                if pattern and not re.search(pattern, name, re.I):
                    continue
                extract_path = out / Path(name).name
                with zf.open(name) as src, open(extract_path, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                ArchiveExtractor._record_extracted(files, name, extract_path)
        return files

    @staticmethod
    def _extract_tar(archive: str, out: Path, pattern) -> Dict[str, str]:
        files: Dict[str, str] = {}
        with tarfile.open(archive, "r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                if pattern and not re.search(pattern, member.name, re.I):
                    continue
                extract_path = out / Path(member.name).name
                src = tf.extractfile(member)
                if src is not None:
                    with src, open(extract_path, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    ArchiveExtractor._record_extracted(files, member.name, extract_path)
        return files

    @staticmethod
    def _extract_7z(archive: str, out: Path, pattern) -> Dict[str, str]:
        files: Dict[str, str] = {}
        with py7zr.SevenZipFile(archive, "r") as zf:
            for name in zf.getnames():
                if pattern and not re.search(pattern, name, re.I):
                    continue
                zf.extract(out, [name])
                extract_path = out / Path(name).name
                ArchiveExtractor._record_extracted(files, name, extract_path)
        return files

    @staticmethod
    def _extract_rar(archive: str, out: Path, pattern) -> Dict[str, str]:
        files: Dict[str, str] = {}
        with rarfile.RarFile(archive, "r") as rf:
            for name in rf.namelist():
                if pattern and not re.search(pattern, name, re.I):
                    continue
                rf.extract(name, out)
                extract_path = out / Path(name).name
                ArchiveExtractor._record_extracted(files, name, extract_path)
        return files

    @staticmethod
    def _extract_spd(archive: str, out: Path, pattern) -> Dict[str, str]:
        files: Dict[str, str] = {}
        try:
            with open(archive, "rb") as f:
                offset = 1024
                file_count = 0
                size = os.path.getsize(archive)
                while offset < size:
                    f.seek(offset)
                    chunk = f.read(16)
                    if len(chunk) < 16:
                        break
                    if chunk.startswith((b"\x7FELF", b"MZ", b"ANDROID!")):
                        file_name = f"extracted_{file_count}.bin"
                        f.seek(offset)
                        data = f.read(0x100000)
                        extract_path = out / file_name
                        with open(extract_path, "wb") as out_file:
                            out_file.write(data)
                        files[file_name] = str(extract_path)
                        file_count += 1
                        offset += len(data)
                    else:
                        offset += 1024
        except Exception as e:
            logger.error(f"SPD extraction error: {e}")
        return files


class CompressionHandler:
    @staticmethod
    def compress_file(input_file: str, output_file: str, compression: CompressionType) -> bool:
        try:
            with open(input_file, "rb") as f_in:
                data = f_in.read()
            if compression == CompressionType.GZIP:
                with gzip.open(output_file, "wb", compresslevel=9) as f_out:
                    f_out.write(data)
            elif compression == CompressionType.LZMA:
                with lzma.open(output_file, "wb", preset=9) as f_out:
                    f_out.write(data)
            elif compression == CompressionType.BZ2:
                with bz2.open(output_file, "wb", compresslevel=9) as f_out:
                    f_out.write(data)
            elif compression == CompressionType.LZ4 and LZ4_AVAILABLE:
                with lz4.frame.open(output_file, "wb") as f_out:
                    f_out.write(data)
            else:
                with open(output_file, "wb") as f_out:
                    f_out.write(data)
            return True
        except Exception as e:
            logger.error(f"Compression error: {e}")
            return False


class PartitionTableReader:
    GPT_HEADER_OFFSET = 0x200
    GPT_SIGNATURE = b"EFI PART"
    MBR_SIGNATURE = b"\x55\xAA"

    @staticmethod
    def read_gpt_table(data: bytes) -> Dict[str, PartitionInfo]:
        partitions: Dict[str, PartitionInfo] = {}
        try:
            if data[PartitionTableReader.GPT_HEADER_OFFSET : PartitionTableReader.GPT_HEADER_OFFSET + 8] != PartitionTableReader.GPT_SIGNATURE:
                return {}
            gpt_header = data[PartitionTableReader.GPT_HEADER_OFFSET : PartitionTableReader.GPT_HEADER_OFFSET + 92]
            num_entries = struct.unpack("<I", gpt_header[80:84])[0]
            entry_size = struct.unpack("<I", gpt_header[84:88])[0]
            entry_start = 0x400
            for i in range(min(num_entries, 128)):
                entry_offset = entry_start + (i * entry_size)
                entry = data[entry_offset : entry_offset + entry_size]
                if len(entry) < 128 or entry[:16] == b"\x00" * 16:
                    continue
                type_guid = entry[:16]
                unique_guid = entry[16:32]
                first_lba = struct.unpack("<Q", entry[32:40])[0]
                last_lba = struct.unpack("<Q", entry[40:48])[0]
                name = entry[56:128].decode("utf-16le", errors="ignore").rstrip("\x00")
                if name:
                    size = (last_lba - first_lba + 1) * 512
                    is_critical = name.lower() in {"bootloader", "uboot", "boot", "recovery", "gpt"}
                    partitions[name.lower()] = PartitionInfo(
                        name=name.lower(),
                        address=first_lba * 512,
                        size=size,
                        is_critical=is_critical,
                        description=f"GPT partition (LBA {first_lba}-{last_lba})",
                        uuid=unique_guid.hex(),
                        type_guid=type_guid.hex(),
                    )
            return partitions
        except Exception as e:
            logger.error(f"GPT parsing error: {e}")
            return {}

    @staticmethod
    def read_mbr_table(data: bytes) -> Dict[str, PartitionInfo]:
        partitions: Dict[str, PartitionInfo] = {}
        try:
            if data[510:512] != PartitionTableReader.MBR_SIGNATURE:
                return {}
            for i in range(4):
                entry_offset = 446 + (i * 16)
                entry = data[entry_offset : entry_offset + 16]
                if entry[4] == 0:
                    continue
                lba_start = struct.unpack("<I", entry[8:12])[0]
                num_sectors = struct.unpack("<I", entry[12:16])[0]
                if num_sectors > 0:
                    name = f"mbr_{i}"
                    partitions[name] = PartitionInfo(
                        name=name,
                        address=lba_start * 512,
                        size=num_sectors * 512,
                        is_critical=False,
                        description=f"MBR partition {i} (type {entry[4]:02X})",
                    )
            return partitions
        except Exception as e:
            logger.error(f"MBR parsing error: {e}")
            return {}


class ConfigManager:
    def __init__(self, config_path: str = ".spdtool.json"):
        self.config_path = Path.home() / config_path
        self.config: Dict = {}
        self.profiles: Dict[str, DeviceProfile] = {}
        self.load_config()

    def load_config(self):
        if self.config_path.exists():
            try:
                with open(self.config_path, "r") as f:
                    self.config = json.load(f)
                for name, data in self.config.get("profiles", {}).items():
                    self.profiles[name] = DeviceProfile.from_dict(data)
            except Exception as e:
                logger.warning(f"Failed to load config: {e}")

    def save_config(self):
        try:
            self.config["profiles"] = {k: v.to_dict() for k, v in self.profiles.items()}
            with open(self.config_path, "w") as f:
                json.dump(self.config, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save config: {e}")

    def add_profile(self, profile: DeviceProfile):
        self.profiles[profile.name] = profile
        self.save_config()

    def get_profile(self, name: str) -> Optional[DeviceProfile]:
        return self.profiles.get(name)

    def list_profiles(self) -> List[str]:
        return list(self.profiles.keys())


class TermuxFdTransport:
    """Raw file-descriptor transport for TERMUX_USB_FD in no-root Termux."""

    def __init__(self, fd: int, timeout: float = 2.0):
        self.fd = fd
        self.timeout = timeout
        self.is_open = True

    def write(self, data: bytes) -> int:
        view = memoryview(data)
        total = 0
        while total < len(data):
            written = os.write(self.fd, view[total:])
            if written <= 0:
                break
            total += written
        return total

    def flush(self):
        return None

    @property
    def in_waiting(self) -> int:
        return 1

    def read(self, size: int = 4096) -> bytes:
        try:
            return os.read(self.fd, size)
        except BlockingIOError:
            return b""

    def close(self):
        if self.is_open:
            self.is_open = False
            try:
                os.close(self.fd)
            except OSError:
                pass


class SPDDevice:
    CRITICAL_PARTS = {"bootloader", "uboot", "gpt", "boot", "recovery"}

    def __init__(
        self,
        port: str,
        baudrate: int = 115200,
        timeout: float = 2.0,
        profile: Optional[DeviceProfile] = None,
        device_id: Optional[str] = None,
        usb_fd: Optional[int] = None,
    ):
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.usb_fd = usb_fd
        self.serial_conn: Any = None
        self.state = DeviceState.DISCONNECTED
        self.chunk_size = 0x4000
        self.partitions: Dict[str, PartitionInfo] = {}
        self.use_mmap = True
        self.profile = profile
        self.device_id = device_id or port
        self.logger = logging.getLogger(f"SPDTool.{self.device_id}")

        if profile:
            self.baudrate = profile.baudrate
            self.chunk_size = profile.chunk_size
            self.timeout = profile.timeout
            if profile.partitions:
                self._parse_profile_partitions(profile.partitions)

    def _parse_profile_partitions(self, data: Dict):
        for name, info in data.items():
            self.partitions[name] = PartitionInfo(
                name=name,
                address=info.get("address", 0),
                size=info.get("size", 0),
                is_critical=info.get("is_critical", name in self.CRITICAL_PARTS),
                description=info.get("description", ""),
            )

    def connect(self) -> bool:
        if self.usb_fd is not None:
            self.serial_conn = TermuxFdTransport(self.usb_fd, timeout=self.timeout)
            self.state = DeviceState.CONNECTED
            self.logger.info(f"Connected via TERMUX_USB_FD={self.usb_fd}")
            return True

        if not SERIAL_AVAILABLE:
            self.logger.error("pyserial not installed and TERMUX_USB_FD not set")
            self.state = DeviceState.ERROR
            return False

        try:
            self.serial_conn = serial.Serial(
                self.port,
                self.baudrate,
                timeout=self.timeout,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                write_timeout=5.0,
            )
            time.sleep(0.2)
            self.state = DeviceState.CONNECTED
            self.logger.info(f"Connected to {self.port} at {self.baudrate} baud")
            return True
        except Exception as e:
            self.logger.error(f"Connection failed: {e}")
            self.state = DeviceState.ERROR
            return False

    def disconnect(self):
        if self.serial_conn and getattr(self.serial_conn, "is_open", False):
            try:
                self.serial_conn.close()
                self.state = DeviceState.DISCONNECTED
                self.logger.info("Disconnected")
            except Exception as e:
                self.logger.warning(f"Disconnect error: {e}")

    def send_command(
        self,
        command: int,
        data: bytes = b"",
        wait_response: bool = True,
        response_timeout: float = 5.0,
    ) -> bytes:
        if not self.serial_conn or not getattr(self.serial_conn, "is_open", False):
            raise RuntimeError("Not connected")
        try:
            length = 1 + len(data)
            header = struct.pack("<H", length)
            payload = bytes([command]) + data
            checksum = 0
            for b in payload:
                checksum ^= b
            packet = b"\x7E" + header + payload + bytes([checksum]) + b"\x7E"
            self.serial_conn.write(packet)
            self.serial_conn.flush()
            if not wait_response:
                return b""

            start_time = time.time()
            resp = b""
            while time.time() - start_time < response_timeout:
                if self.serial_conn.in_waiting:
                    chunk = self.serial_conn.read(4096)
                    if chunk:
                        resp += chunk
                        if resp.startswith(b"\x7E") and resp.endswith(b"\x7E"):
                            return self._parse_response(resp)
                time.sleep(0.01)
            self.logger.warning(f"Command timeout after {response_timeout}s")
            return b""
        except Exception as e:
            self.logger.error(f"Send command error: {e}")
            return b""

    def _parse_response(self, response: bytes) -> bytes:
        if not response.startswith(b"\x7E") or not response.endswith(b"\x7E"):
            return b""
        frame_data = response[1:-1]
        if len(frame_data) < 3:
            return b""
        resp_len = struct.unpack("<H", frame_data[0:2])[0]
        if len(frame_data) != 2 + resp_len + 1:
            return b""
        resp_payload = frame_data[2 : 2 + resp_len]
        resp_chk = frame_data[2 + resp_len]
        calc_chk = 0
        for b in resp_payload:
            calc_chk ^= b
        return resp_payload if calc_chk == resp_chk else b""

    def wait_for_ack(self, timeout: float = 5.0, retry: int = 3) -> bool:
        for attempt in range(retry):
            resp = self.send_command(SPDCommands.CMD_ACK.value, wait_response=True, response_timeout=timeout)
            if resp and resp[0] == SPDCommands.CMD_ACK.value:
                return True
            if attempt < retry - 1:
                time.sleep(0.25)
        return False

    def handshake(self) -> bool:
        resp = self.send_command(SPDCommands.CMD_HANDSHAKE.value)
        if resp and resp[0] == SPDCommands.CMD_ACK.value:
            self.state = DeviceState.HANDSHAKE_DONE
            self.logger.info("Handshake successful")
            return True
        self.logger.error("Handshake failed")
        return False

    def load_fdl(self, fdl_path: str, stage: int) -> bool:
        if not os.path.exists(fdl_path):
            self.logger.error(f"FDL{stage} file not found: {fdl_path}")
            return False
        with open(fdl_path, "rb") as f:
            fdl_data = f.read()
        file_size = len(fdl_data)
        cmd = SPDCommands.CMD_FDL1_LOAD if stage == 1 else SPDCommands.CMD_FDL2_LOAD
        resp = self.send_command(cmd.value, struct.pack("<I", file_size))
        if not resp or resp[0] != SPDCommands.CMD_ACK.value:
            self.logger.error(f"FDL{stage} load command rejected")
            return False

        total_sent = 0
        pbar = tqdm(total=file_size, unit="B", unit_scale=True, desc=f"FDL{stage}") if TQDM_AVAILABLE else None
        while total_sent < file_size:
            chunk_size = min(self.chunk_size, file_size - total_sent)
            self.serial_conn.write(fdl_data[total_sent : total_sent + chunk_size])
            self.serial_conn.flush()
            total_sent += chunk_size
            if pbar:
                pbar.update(chunk_size)
        if pbar:
            pbar.close()

        if not self.wait_for_ack():
            return False
        self.state = DeviceState.FDL1_LOADED if stage == 1 else DeviceState.READY
        self.logger.info(f"FDL{stage} loaded successfully")
        return True

    def read_flash(self, address: int, length: int, output_file: str, journal: Optional[OperationJournal] = None) -> bool:
        if self.state != DeviceState.READY:
            self.logger.error("FDL2 must be loaded first")
            return False
        total_read = 0
        completed = journal.completed_chunks if journal else set()
        pbar = tqdm(total=length, unit="B", unit_scale=True, desc="Reading") if TQDM_AVAILABLE else None
        with open(output_file, "wb") as f:
            chunk_idx = 0
            while total_read < length:
                chunk_size = min(self.chunk_size, length - total_read)
                if journal and chunk_idx in completed:
                    total_read += chunk_size
                    chunk_idx += 1
                    if pbar:
                        pbar.update(chunk_size)
                    continue
                resp = self.send_command(
                    SPDCommands.CMD_READ_FLASH.value,
                    struct.pack("<II", address + total_read, chunk_size),
                    response_timeout=10.0,
                )
                if not resp or len(resp) < chunk_size + 1:
                    return False
                data = resp[1 : chunk_size + 1]
                f.write(data)
                total_read += len(data)
                if journal:
                    journal.completed_chunks.add(chunk_idx)
                    journal.save(f"{output_file}.journal")
                chunk_idx += 1
                if pbar:
                    pbar.update(len(data))
        if pbar:
            pbar.close()
        if journal and os.path.exists(f"{output_file}.journal"):
            os.remove(f"{output_file}.journal")
        return True

    def write_flash(
        self,
        address: int,
        input_file: str,
        verify: bool = False,
        journal: Optional[OperationJournal] = None,
    ) -> bool:
        if self.state != DeviceState.READY:
            self.logger.error("FDL2 must be loaded first")
            return False
        if not os.path.exists(input_file):
            return False
        file_size = os.path.getsize(input_file)
        total_written = 0
        completed = journal.completed_chunks if journal else set()
        pbar = tqdm(total=file_size, unit="B", unit_scale=True, desc="Writing") if TQDM_AVAILABLE else None

        with open(input_file, "rb") as f:
            data_ctx = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) if (self.use_mmap and file_size > self.chunk_size) else f.read()
            try:
                chunk_idx = 0
                while total_written < file_size:
                    chunk_size = min(self.chunk_size, file_size - total_written)
                    if journal and chunk_idx in completed:
                        total_written += chunk_size
                        chunk_idx += 1
                        if pbar:
                            pbar.update(chunk_size)
                        continue
                    chunk = data_ctx[total_written : total_written + chunk_size]
                    resp = self.send_command(
                        SPDCommands.CMD_WRITE_FLASH.value,
                        struct.pack("<II", address + total_written, chunk_size) + chunk,
                        response_timeout=10.0,
                    )
                    if not resp or resp[0] != SPDCommands.CMD_ACK.value:
                        return False
                    total_written += chunk_size
                    if journal:
                        journal.completed_chunks.add(chunk_idx)
                        journal.save(f"{input_file}.journal")
                    chunk_idx += 1
                    if pbar:
                        pbar.update(chunk_size)
            finally:
                if hasattr(data_ctx, "close"):
                    data_ctx.close()
        if pbar:
            pbar.close()
        if journal and os.path.exists(f"{input_file}.journal"):
            os.remove(f"{input_file}.journal")
        if verify:
            verify_file = input_file + ".verify"
            if not self.read_flash(address, file_size, verify_file):
                return False
            matched = Checksum.calculate(input_file, "sha256") == Checksum.calculate(verify_file, "sha256")
            os.remove(verify_file)
            return matched
        return True

    def erase_flash(self, address: int, length: int, secure: bool = False) -> bool:
        if self.state != DeviceState.READY:
            self.logger.error("FDL2 must be loaded first")
            return False
        cmd_data = struct.pack("<II", address, length) + (b"\x01" if secure else b"")
        resp = self.send_command(SPDCommands.CMD_ERASE_FLASH.value, cmd_data, response_timeout=60.0)
        return bool(resp and resp[0] == SPDCommands.CMD_ACK.value)

    def read_partition_table_from_device(self) -> Dict[str, PartitionInfo]:
        if self.state != DeviceState.READY:
            return {}
        temp_file = tempfile.mktemp(suffix=".bin")
        try:
            if self.read_flash(0, 0x10000, temp_file):
                with open(temp_file, "rb") as f:
                    data = f.read()
                return PartitionTableReader.read_gpt_table(data) or PartitionTableReader.read_mbr_table(data)
            return {}
        finally:
            if os.path.exists(temp_file):
                os.remove(temp_file)

    def load_partitions(self, source: Union[str, Dict, None] = None) -> bool:
        if source is None:
            device_parts = self.read_partition_table_from_device()
            if device_parts:
                self.partitions = device_parts
                return True
            self._load_common_partitions()
            return True
        if isinstance(source, str) and os.path.exists(source):
            with open(source, "r") as f:
                self._parse_profile_partitions(json.load(f))
        elif isinstance(source, dict):
            self._parse_profile_partitions(source)
        return len(self.partitions) > 0

    def _load_common_partitions(self):
        common = {
            "gpt": {"address": 0x0, "size": 0x40000, "is_critical": True, "description": "Partition table"},
            "bootloader": {"address": 0x40000, "size": 0x80000, "is_critical": True, "description": "Bootloader"},
            "uboot": {"address": 0xC0000, "size": 0x40000, "is_critical": True, "description": "U-Boot"},
            "boot": {"address": 0x100000, "size": 0x400000, "is_critical": True, "description": "Kernel/ramdisk"},
            "recovery": {"address": 0x500000, "size": 0x400000, "is_critical": True, "description": "Recovery"},
            "system": {"address": 0x900000, "size": 0x6000000, "is_critical": False, "description": "Android system"},
            "vendor": {"address": 0x6900000, "size": 0x2000000, "is_critical": False, "description": "Vendor files"},
            "userdata": {"address": 0x8900000, "size": 0x10000000, "is_critical": False, "description": "User data"},
            "cache": {"address": 0x18900000, "size": 0x4000000, "is_critical": False, "description": "Cache"},
            "modem": {"address": 0x1E200000, "size": 0x4000000, "is_critical": False, "description": "Modem firmware"},
            "persist": {"address": 0x1D180000, "size": 0x800000, "is_critical": False, "description": "Persistent data"},
        }
        self._parse_profile_partitions(common)

    def _check_partition_critical(self, partition_name: str, force: bool = False) -> bool:
        if partition_name not in self.partitions:
            return True
        part = self.partitions[partition_name]
        if part.is_critical and not force:
            self.logger.error(f"'{partition_name}' is CRITICAL! Use --force to proceed")
            return False
        return True

    def read_partition(self, name: str, output: str, compress: bool = False, compression_type: CompressionType = CompressionType.GZIP) -> bool:
        if name not in self.partitions:
            return False
        part = self.partitions[name]
        if compress:
            tmp = output + ".tmp"
            if not self.read_flash(part.address, part.size, tmp):
                return False
            compressed = output + "." + compression_type.value
            if CompressionHandler.compress_file(tmp, compressed, compression_type):
                os.remove(tmp)
                return True
            shutil.move(tmp, output)
            return True
        return self.read_flash(part.address, part.size, output)

    def write_partition(self, name: str, input_file: str, verify: bool = False, force: bool = False) -> bool:
        if name not in self.partitions or not self._check_partition_critical(name, force):
            return False
        return self.write_flash(self.partitions[name].address, input_file, verify)

    def erase_partition(self, name: str, force: bool = False, secure: bool = False) -> bool:
        if name not in self.partitions or not self._check_partition_critical(name, force):
            return False
        return self.erase_flash(self.partitions[name].address, self.partitions[name].size, secure)

    def backup_partition(self, name: str, backup_dir: str = "backups", compression: CompressionType = CompressionType.NONE) -> Optional[str]:
        if name not in self.partitions:
            return None
        os.makedirs(backup_dir, exist_ok=True)
        base_file = os.path.join(backup_dir, f"{name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.img")
        compress = compression != CompressionType.NONE
        if self.read_partition(name, base_file, compress, compression):
            return f"{base_file}.{compression.value}" if compress else base_file
        return None

    def get_device_info(self) -> Dict:
        resp = self.send_command(SPDCommands.CMD_GET_INFO.value, response_timeout=2.0)
        info = {
            "port": self.port,
            "usb_fd": self.usb_fd,
            "baudrate": self.baudrate,
            "state": self.state.name,
            "partitions_loaded": len(self.partitions),
        }
        if resp:
            info["raw_response"] = resp.hex()
        return info

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.disconnect()


class MultiDeviceManager:
    def __init__(self, max_workers: int = 8):
        self.devices: Dict[str, SPDDevice] = {}
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)

    def scan_ports(self, pattern: Optional[str] = None) -> List[str]:
        if not SERIAL_AVAILABLE:
            return []
        ports = []
        for port in serial.tools.list_ports.comports():
            if pattern and not re.search(pattern, port.device):
                continue
            if any(x in port.description.lower() for x in ("spd", "spreadtrum", "unisoc", "sprd", "diag")):
                ports.append(port.device)
        return ports

    def add_device(self, port: str, **kwargs) -> Optional[SPDDevice]:
        device = SPDDevice(port, device_id=port, **kwargs)
        if device.connect():
            self.devices[port] = device
            return device
        return None

    def disconnect_all(self):
        for device in self.devices.values():
            device.disconnect()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.disconnect_all()
        self.executor.shutdown()


class BatchProcessor:
    @staticmethod
    def load_batch_file(filepath: str) -> List[Dict]:
        ext = Path(filepath).suffix.lower()
        if ext in (".yaml", ".yml") and YAML_AVAILABLE:
            with open(filepath, "r") as f:
                return yaml.safe_load(f)
        if ext == ".json":
            with open(filepath, "r") as f:
                return json.load(f)
        raise ValueError(f"Unsupported batch file format: {ext}")

    @staticmethod
    def execute(device: SPDDevice, batch_file: str, force: bool = False) -> bool:
        operations = BatchProcessor.load_batch_file(batch_file)
        for op in operations:
            op_type = op.get("type")
            ok = False
            if op_type == "read":
                ok = device.read_flash(op["address"], op["length"], op["output"])
            elif op_type == "write":
                ok = device.write_flash(op["address"], op["input"], op.get("verify", False))
            elif op_type == "erase":
                ok = device.erase_flash(op["address"], op["length"], op.get("secure", False))
            elif op_type == "readpart":
                ct = CompressionType(op.get("compression", "none"))
                ok = device.read_partition(op["partition"], op["output"], ct != CompressionType.NONE, ct)
            elif op_type == "writepart":
                ok = device.write_partition(op["partition"], op["input"], op.get("verify", False), force)
            elif op_type == "erasepart":
                ok = device.erase_partition(op["partition"], force, op.get("secure", False))
            elif op_type == "backup":
                ct = CompressionType(op.get("compression", "none"))
                ok = device.backup_partition(op["partition"], op.get("backup_dir", "backups"), ct) is not None
            if not ok:
                return False
        return True


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=f"SPDTool V3 Pro NoRoot v{__version__}")
    parser.add_argument("port", nargs="?", help="Serial port, 'termux-usb', 'multi', or 'profile'")
    parser.add_argument(
        "command",
        nargs="?",
        choices=[
            "handshake", "loadfdl1", "loadfdl2", "read", "write", "erase",
            "readpart", "writepart", "erasepart", "backup", "listparts", "info",
            "extractpac", "batch", "ota", "profile", "scan",
        ],
    )
    parser.add_argument("args", nargs="*")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--timeout", type=float, default=2.0)
    parser.add_argument("--scan", action="store_true")
    parser.add_argument("--fdl1")
    parser.add_argument("--fdl2")
    parser.add_argument("--pac")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--secure-erase", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--compress", choices=["none", "gz", "xz", "bz2", "lz4"], default="none")
    parser.add_argument("--profile")
    parser.add_argument("--chip")
    parser.add_argument("--no-mmap", action="store_true")
    parser.add_argument("--chunk-size", type=int, default=0x4000)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--log")
    parser.add_argument("--json-log", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--batch-file")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main():
    parser = create_parser()
    args = parser.parse_args()
    log_level = logging.DEBUG if args.debug else (logging.WARNING if args.quiet else logging.INFO)
    global logger
    logger = setup_logging(log_level, args.log, args.json_log)
    config = ConfigManager()

    if args.port == "profile" or args.command == "profile":
        if not args.args:
            parser.error("Profile subcommand required: create, list, show, delete")
        sub = args.args[0]
        if sub == "list":
            for name in config.list_profiles():
                p = config.get_profile(name)
                print(f"  {name:<20} Chip: {p.chip}")
            return
        if sub == "create":
            if len(args.args) < 2 or not args.chip:
                parser.error("Usage: profile create <name> --chip <chip>")
            config.add_profile(DeviceProfile(args.args[1], args.chip, args.baud, args.chunk_size, args.timeout, args.fdl1, args.fdl2, args.pac))
            return
        if sub == "show" and len(args.args) >= 2:
            p = config.get_profile(args.args[1])
            print(json.dumps(p.to_dict(), indent=2) if p else "Not found")
            return
        if sub == "delete" and len(args.args) >= 2 and args.args[1] in config.profiles:
            del config.profiles[args.args[1]]
            config.save_config()
            return

    if args.command == "listparts" and not args.port:
        d = SPDDevice("dummy")
        d._load_common_partitions()
        for name, part in sorted(d.partitions.items()):
            print(f"{name:<15} 0x{part.address:08X}   {part.size / (1024*1024):6.1f} MB   {part.description}")
        return

    if args.command == "extractpac":
        if not args.args:
            parser.error("PAC file required")
        extracted = ArchiveExtractor.extract(args.args[0], args.args[1] if len(args.args) > 1 else f"{args.args[0]}_extracted")
        sys.exit(0 if extracted else 1)

    usb_fd_env = os.environ.get("TERMUX_USB_FD")
    usb_fd = int(usb_fd_env) if (usb_fd_env and usb_fd_env.isdigit()) else None

    if not args.port and usb_fd is None:
        parser.error("Port or TERMUX_USB_FD required")

    profile = config.get_profile(args.profile) if args.profile else None
    device = SPDDevice(args.port or "termux-usb", args.baud, args.timeout, profile, usb_fd=usb_fd)
    device.chunk_size = args.chunk_size
    device.use_mmap = not args.no_mmap

    success = False
    try:
        if not device.connect():
            sys.exit(1)
        if args.pac:
            extracted = ArchiveExtractor.extract(args.pac, f"{args.pac}_extracted")
            args.fdl1 = args.fdl1 or extracted.get("fdl1")
            args.fdl2 = args.fdl2 or extracted.get("fdl2")
        if profile:
            args.fdl1 = args.fdl1 or profile.fdl1_path
            args.fdl2 = args.fdl2 or profile.fdl2_path
        if args.command in {"readpart", "writepart", "erasepart", "backup", "read", "write", "erase", "ota"}:
            if args.fdl1 and not device.load_fdl(args.fdl1, 1):
                sys.exit(1)
            if args.fdl2 and not device.load_fdl(args.fdl2, 2):
                sys.exit(1)

        cmd = args.command
        if cmd == "handshake":
            success = device.handshake()
        elif cmd == "loadfdl1":
            success = device.load_fdl(args.args[0] if args.args else args.fdl1, 1)
        elif cmd == "loadfdl2":
            success = device.load_fdl(args.args[0] if args.args else args.fdl2, 2)
        elif cmd == "read":
            journal = OperationJournal.load(args.args[2] + ".journal") if (args.resume and os.path.exists(args.args[2] + ".journal")) else None
            success = device.read_flash(int(args.args[0], 0), int(args.args[1], 0), args.args[2], journal)
        elif cmd == "write":
            journal = OperationJournal.load(args.args[1] + ".journal") if (args.resume and os.path.exists(args.args[1] + ".journal")) else None
            success = device.write_flash(int(args.args[0], 0), args.args[1], args.verify, journal)
        elif cmd == "erase":
            success = device.erase_flash(int(args.args[0], 0), int(args.args[1], 0), args.secure_erase)
        elif cmd == "readpart":
            device.load_partitions()
            ct = CompressionType(args.compress)
            success = device.read_partition(args.args[0], args.args[1], ct != CompressionType.NONE, ct)
        elif cmd == "writepart":
            device.load_partitions()
            success = device.write_partition(args.args[0], args.args[1], args.verify, args.force)
        elif cmd == "erasepart":
            device.load_partitions()
            success = device.erase_partition(args.args[0], args.force, args.secure_erase)
        elif cmd == "backup":
            device.load_partitions()
            ct = CompressionType(args.compress)
            success = device.backup_partition(args.args[0], args.args[1] if len(args.args) > 1 else "backups", ct) is not None
        elif cmd == "listparts":
            device.load_partitions()
            for name, part in sorted(device.partitions.items()):
                print(f"{name:<15} 0x{part.address:08X}   {part.size / (1024*1024):6.1f} MB   {part.description}")
            success = True
        elif cmd == "info":
            print(json.dumps(device.get_device_info(), indent=2))
            success = True
        elif cmd == "batch":
            success = BatchProcessor.execute(device, args.batch_file, args.force)
        elif cmd == "ota" and args.pac:
            device.load_partitions()
            extracted = ArchiveExtractor.extract(args.pac, f"{args.pac}_ota")
            for part_name, img_file in extracted.items():
                if part_name in ("fdl1", "fdl2"):
                    continue
                for p in device.partitions:
                    if p in img_file.lower():
                        if not device.write_partition(p, img_file, args.verify, args.force):
                            sys.exit(1)
                        break
            success = True
    finally:
        device.disconnect()

    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
'''


def _format_ts() -> str:
    return time.strftime("%H:%M:%S")


def _print_status(level: str, color: str, msg: str) -> None:
    reset = "\033[0m"
    sys.stdout.write(f"\r\033[K[{_format_ts()}] {color}[{level}]{reset} {msg}\n")
    sys.stdout.flush()


def _preprepare_mtk_cli(cli_path: str, wrapper_path: str) -> None:
    """Write and bytecode-compile mtk_cli.py before USB scanning to protect the flash window."""
    if not os.path.exists(cli_path) or os.path.getsize(cli_path) == 0:
        with open(cli_path, "w", encoding="utf-8") as f:
            f.write(MTK_CLI_SOURCE.lstrip())
    os.chmod(cli_path, 0o755)
    subprocess.run(
        [sys.executable, "-m", "py_compile", wrapper_path, cli_path],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _build_callback_script(script_path: str, forward_args: list[str]) -> str:
    quoted_script = shlex.quote(script_path)
    quoted_args = " ".join(shlex.quote(arg) for arg in forward_args)
    if quoted_args:
        return (
            'export TERMUX_USB_FD="$1"; '
            f'exec {shlex.quote(sys.executable)} {quoted_script} {quoted_args}'
        )
    return f'export TERMUX_USB_FD="$1"; exec {shlex.quote(sys.executable)} {quoted_script}'


def start_unisoc_bridge() -> None:
    wrapper_path = os.path.abspath(__file__)
    base_dir = os.path.dirname(wrapper_path)
    cli_path = os.path.join(base_dir, "mtk_cli.py")
    forward_args = sys.argv[1:]

    prep_start = time.monotonic()
    _preprepare_mtk_cli(cli_path, wrapper_path)
    prep_ms = (time.monotonic() - prep_start) * 1000.0

    print("--- Unisoc Universal No-Root Bridge ---")
    _print_status("PREP", "\033[34m", f"mtk_cli.py ready in {prep_ms:.0f} ms")

    start_time = time.monotonic()
    polls = 0

    while True:
        try:
            polls += 1
            elapsed = max(time.monotonic() - start_time, 1e-6)
            rate = polls / elapsed
            sys.stdout.write(
                f"\r\033[K[{_format_ts()}] \033[36m[SCAN]\033[0m "
                f"Scanning Unisoc BootROM/Loader... "
                f"({polls} polls | {rate:.1f}/s | ETA --:--)"
            )
            sys.stdout.flush()

            proc = subprocess.run(
                ["termux-usb", "-l"],
                capture_output=True,
                text=True,
                check=False,
            )
            output = (proc.stdout or "").strip()

            if "/dev/bus/usb/" in output:
                candidates = [
                    line.strip().strip('",[] ')
                    for line in output.splitlines()
                    if "/dev/bus/usb/" in line
                ]
                address = candidates[0] if candidates else ""

                if address:
                    _print_status("+", "\033[32m", f"Caught interface target at: {address}")
                    callback_cmd = _build_callback_script(cli_path, forward_args)

                    child = subprocess.Popen(
                        ["termux-usb", "-r", "-e", callback_cmd, address],
                        preexec_fn=os.setsid,
                    )
                    try:
                        rc = child.wait()
                    except KeyboardInterrupt:
                        try:
                            os.killpg(os.getpgid(child.pid), signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                        child.wait()
                        _print_status("!", "\033[33m", "Interrupted by user (Ctrl+C).")
                        sys.exit(130)

                    if rc != 0:
                        _print_status(
                            "-",
                            "\033[31m",
                            f"mtk_cli.py exited with status {rc}.",
                        )
                        sys.exit(rc)

                    print(
                        "The Given Command Has Finished Successfully, "
                        "You can Safely Disconnect the Target Phone"
                    )
                    return

        except KeyboardInterrupt:
            _print_status("!", "\033[33m", "Scan stopped by user (Ctrl+C).")
            sys.exit(130)
        except FileNotFoundError:
            _print_status(
                "-",
                "\033[31m",
                "termux-usb not found. Install termux-api and Termux:API app.",
            )
            sys.exit(1)
        except Exception as exc:
            _print_status("!", "\033[33m", f"Transient scan error: {exc}")

        time.sleep(0.05)


if __name__ == "__main__":
    start_unisoc_bridge()
