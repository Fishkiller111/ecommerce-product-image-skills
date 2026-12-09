#!/usr/bin/env python3
"""Local product extraction and non-generative, color-managed-looking tone adjustments."""
import argparse
import ctypes
import hashlib
import importlib.metadata
import inspect
import io
import json
import math
import os
from pathlib import Path
import platform
import shutil
import site
import struct
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageCms, ImageEnhance, ImageFilter, ImageOps
from product_edges import (
    recover_retracted_edge_rgb, refine_product_mask, trim_white_bg_dark_fringe,
)
from product_finishing import alignment_angle, clean_surface, fit_canvas
from finish_recipe import (
    antialias_opaque_mask, decontaminate_opaque_edge, decontaminate_soft_edge,
    outline_mask, palette_grade, remove_fringe,
)


LUMA_WEIGHTS = np.array([.2126, .7152, .0722], dtype=np.float32)

DEFAULT_REMBG_MODEL = 'birefnet-general'
BIREFNET_GENERAL_URL = 'https://github.com/danielgatis/rembg/releases/download/v0.0.0/BiRefNet-general-epoch_244.onnx'
BIREFNET_GENERAL_MD5 = '7a35a0141cbbc80de11d9c9a28f52697'
COARSE_GUIDED_MODELS = ('macOS Vision', 'rembg-u2net', 'rembg-u2netp', 'rembg-silueta')
MODERN_SOFT_REMBG_PREFIXES = ('rembg-birefnet', 'rembg-bria-rmbg', 'rembg-ben3', 'rembg-isnet')
VITMATTE_VARIANTS = (
    'small-distinctions-646',
    'small-composition-1k',
    'base-distinctions-646',
    'base-composition-1k',
)
IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tif', '.tiff'}
DISCRETE_GPU_PROVIDERS = ('CUDAExecutionProvider', 'ROCMExecutionProvider', 'DmlExecutionProvider')
GPU_PROVIDERS = (*DISCRETE_GPU_PROVIDERS, 'CoreMLExecutionProvider')
ORT_DISTRIBUTION_NAMES = (
    'onnxruntime',
    'onnxruntime-gpu',
    'onnxruntime-directml',
    'onnxruntime-rocm',
    'onnxruntime-openvino',
)
_VIRTUAL_GPU_KEYWORDS = (
    'microsoft basic display', 'microsoft remote display', '基本显示适配器', '远程显示',
    'virtual', 'vmware', 'parallels', 'citrix', 'hyper-v', 'rdp', 'oray', 'todesk',
    'sunlogin', 'spacedesk', 'parsec',
)
MIN_CUDA12_WINDOWS_DRIVER = (527, 41)
MIN_DIRECTML_WINDOWS_BUILD = 18362  # Windows 10 1903+
_ORT_GPU_PRELOADED = False
_DLL_DIR_HANDLES = []


def _safe_stderr(message):
    try:
        print(message, file=sys.stderr, flush=True)
    except UnicodeEncodeError:
        enc = getattr(sys.stderr, 'encoding', None) or 'utf-8'
        safe = message.encode(enc, errors='replace').decode(enc, errors='replace')
        print(safe, file=sys.stderr, flush=True)


def _parse_driver_version(text):
    parts = []
    for token in (text or '').strip().split('.'):
        digits = ''.join(ch for ch in token if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
        if len(parts) == 2:
            break
    if not parts:
        return None
    return (parts[0], parts[1] if len(parts) > 1 else 0)


def _windows_build_number():
    if sys.platform != 'win32' or not hasattr(sys, 'getwindowsversion'):
        return None
    try:
        return int(sys.getwindowsversion().build)
    except Exception:
        return None


def _windows_vc_runtime_present():
    if sys.platform != 'win32':
        return None
    try:
        ctypes.WinDLL('vcruntime140_1.dll')
        return True
    except OSError:
        return False


def source_rgba(path):
    with Image.open(path) as source:
        oriented = ImageOps.exif_transpose(source)
        image = oriented.convert('RGBA')
        profile = oriented.info.get('icc_profile')
        if not profile:
            return image, 'assumed-sRGB'
        # Normalize tagged source colors before interpreting any sRGB recipe swatches.
        color = oriented if oriented.mode in ('RGB', 'CMYK', 'L') else (
            oriented.getchannel('L') if oriented.mode == 'LA' else image.convert('RGB')
        )
        try:
            srgb = ImageCms.profileToProfile(
                color, io.BytesIO(profile), ImageCms.createProfile('sRGB'), outputMode='RGB',
            )
        except ImageCms.PyCMSError as exc:
            raise ValueError('无法将原图 ICC 转换为 sRGB，请先导出为有正常色彩配置的 sRGB 图像') from exc
        srgb.putalpha(image.getchannel('A'))
        return srgb, 'ICC-to-sRGB'


def rembg_cache_roots():
    data_home = os.environ.get('XDG_DATA_HOME')
    root = Path(data_home).expanduser() if data_home else Path.home()
    model_home = os.environ.get('U2NET_HOME')
    legacy_cache = Path(model_home or root/'.u2net').expanduser()
    default_cache = root/('rembg' if data_home else '.rembg')
    cache = legacy_cache if model_home else Path(os.environ.get('REMBG_HOME') or default_cache).expanduser()
    return cache, legacy_cache


def rembg_model_path(model):
    cache, legacy_cache = rembg_cache_roots()
    # Fixed default model is birefnet-general unless the caller explicitly overrides --model.
    # Mirror danielgatis/rembg's cache layout (~/.rembg/models/<name>/<name>.onnx)
    # and fall back to legacy flat ~/.u2net/<name>.onnx without triggering network calls.
    name = DEFAULT_REMBG_MODEL if model is None else model
    filename = f'{name}.onnx'
    for candidate in (cache/'models'/name/filename, legacy_cache/filename):
        if candidate.is_file():
            return name, candidate
    return name, cache/'models'/name/filename


def vitmatte_model_path(variant):
    cache, legacy_cache = rembg_cache_roots()
    fname = f'vitmatte-{variant}.onnx'
    for candidate in (cache/'models'/'vitmatte'/fname, legacy_cache/fname):
        if candidate.is_file():
            return candidate
    return cache/'models'/'vitmatte'/fname


def _is_virtual_gpu_name(name):
    lowered = (name or '').strip().lower()
    if not lowered:
        return True
    return any(keyword in lowered for keyword in _VIRTUAL_GPU_KEYWORDS)


def _find_nvidia_smi():
    found = shutil.which('nvidia-smi')
    if found:
        return found
    if sys.platform == 'win32':
        candidates = (
            Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'nvidia-smi.exe',
            Path(r'C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe'),
        )
        for path in candidates:
            if path.is_file():
                return str(path)
    return None


def detect_system_gpus():
    """Detect physical GPU hardware (NVIDIA/AMD/Intel) without third-party packages."""
    gpus = []
    subproc_kw = {'capture_output': True, 'encoding': 'utf-8', 'errors': 'replace', 'check': False}
    if sys.platform == 'win32':
        subproc_kw['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

    nvsmi = _find_nvidia_smi()
    if nvsmi:
        try:
            proc = subprocess.run(
                [nvsmi, '--query-gpu=name,driver_version,memory.total', '--format=csv,noheader'],
                timeout=5, **subproc_kw,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    parts = [p.strip() for p in line.split(',')]
                    if parts and parts[0]:
                        driver = parts[1] if len(parts) > 1 else ''
                        parsed_driver = _parse_driver_version(driver)
                        old_for_cuda12 = (
                            sys.platform == 'win32'
                            and parsed_driver is not None
                            and parsed_driver < MIN_CUDA12_WINDOWS_DRIVER
                        )
                        gpu = {
                            'vendor': 'nvidia',
                            'name': parts[0],
                            'driver': driver,
                            'memory': parts[2] if len(parts) > 2 else '',
                            'recommended_device': 'dml' if old_for_cuda12 else 'cuda',
                        }
                        if old_for_cuda12:
                            gpu['driver_too_old_for_cuda12'] = True
                        gpus.append(gpu)
        except (OSError, subprocess.SubprocessError):
            pass

    if not gpus and sys.platform == 'win32':
        try:
            ps_script = (
                '[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); '
                "Get-CimInstance Win32_VideoController | ForEach-Object { ($_.Name) + '|' + ($_.AdapterCompatibility) }"
            )
            proc = subprocess.run(
                [
                    'powershell', '-NoLogo', '-NonInteractive', '-NoProfile',
                    '-ExecutionPolicy', 'Bypass', '-Command', ps_script,
                ],
                timeout=8, **subproc_kw,
            )
            if proc.returncode == 0:
                seen = set()
                for line in proc.stdout.splitlines():
                    if '|' not in line:
                        continue
                    name, compat = (part.strip() for part in line.split('|', 1))
                    if _is_virtual_gpu_name(name) or name in seen:
                        continue
                    seen.add(name)
                    low = f'{name} {compat}'.lower()
                    if 'nvidia' in low:
                        vendor, rec = 'nvidia', 'cuda'
                    elif 'amd' in low or 'radeon' in low or 'ati ' in low:
                        vendor, rec = 'amd', 'dml'
                    elif 'intel' in low:
                        vendor, rec = 'intel', 'dml'
                    else:
                        vendor, rec = 'unknown', 'dml'
                    gpus.append({
                        'vendor': vendor,
                        'name': name,
                        'driver': '',
                        'memory': '',
                        'recommended_device': rec,
                    })
                vendor_rank = {'nvidia': 0, 'amd': 1, 'intel': 2, 'unknown': 3}
                gpus.sort(key=lambda g: vendor_rank.get(g['vendor'], 3))
        except (OSError, subprocess.SubprocessError):
            pass

    if not gpus and sys.platform.startswith('linux'):
        if shutil.which('rocm-smi') or Path('/dev/kfd').exists():
            gpus.append({
                'vendor': 'amd',
                'name': 'AMD ROCm GPU',
                'driver': '',
                'memory': '',
                'recommended_device': 'rocm',
            })

    if not gpus and sys.platform == 'darwin' and platform.machine() == 'arm64':
        gpus.append({
            'vendor': 'apple',
            'name': 'Apple Silicon GPU',
            'driver': '',
            'memory': '',
            'recommended_device': 'coreml',
        })

    return gpus


def installed_ort_packages():
    found = {}
    for pkg in ORT_DISTRIBUTION_NAMES:
        try:
            found[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            continue
    return found


def prepare_ort_gpu_runtime():
    """Register pip-installed CUDA/cuDNN DLL directories and call ort.preload_dlls() if present."""
    global _ORT_GPU_PRELOADED
    if _ORT_GPU_PRELOADED:
        return
    _ORT_GPU_PRELOADED = True

    if sys.platform == 'win32':
        roots = []
        try:
            roots.extend(site.getsitepackages())
        except Exception:
            pass
        try:
            user_site = site.getusersitepackages()
            if user_site:
                roots.append(user_site)
        except Exception:
            pass
        roots.extend(sys.path)

        dll_dirs = []
        seen = set()
        for raw_root in roots:
            if not raw_root:
                continue
            base = Path(raw_root)
            if not base.is_dir():
                continue
            nvidia_root = base / 'nvidia'
            if nvidia_root.is_dir():
                for sub in nvidia_root.iterdir():
                    for rel in ('bin', 'lib'):
                        candidate = sub / rel
                        if candidate.is_dir():
                            resolved = str(candidate.resolve())
                            if resolved not in seen:
                                seen.add(resolved)
                                dll_dirs.append(resolved)
            for extra_rel in (('torch', 'lib'), ('onnxruntime', 'capi')):
                extra_dir = base.joinpath(*extra_rel)
                if extra_dir.is_dir():
                    resolved = str(extra_dir.resolve())
                    if resolved not in seen:
                        seen.add(resolved)
                        dll_dirs.append(resolved)

        current_path = os.environ.get('PATH', '')
        path_parts = [p for p in current_path.split(os.pathsep) if p]
        add_dll_directory = getattr(os, 'add_dll_directory', None)
        for directory in dll_dirs:
            if callable(add_dll_directory):
                try:
                    _DLL_DIR_HANDLES.append(add_dll_directory(directory))
                except OSError:
                    pass
            if directory not in path_parts:
                path_parts.insert(0, directory)
        if dll_dirs:
            os.environ['PATH'] = os.pathsep.join(path_parts)

    try:
        import onnxruntime as ort
        preload = getattr(ort, 'preload_dlls', None)
        if callable(preload):
            params = inspect.signature(preload).parameters
            preload_kw = {}
            if 'cuda' in params:
                preload_kw['cuda'] = True
            if 'cudnn' in params:
                preload_kw['cudnn'] = True
            if 'msvc' in params and sys.platform == 'win32':
                preload_kw['msvc'] = True
            preload(**preload_kw)
    except Exception:
        pass


def gpu_setup_hint(gpus=None, ort_packages=None):
    gpus = detect_system_gpus() if gpus is None else gpus
    ort_packages = installed_ort_packages() if ort_packages is None else ort_packages
    skill_dir = Path(__file__).resolve().parents[1]
    parts = []
    if _windows_vc_runtime_present() is False:
        parts.append(
            '检测到缺少 Windows 10 x64 Visual C++ 2015-2022 运行库（vcruntime140_1.dll），'
            '请先安装 https://aka.ms/vs/17/release/vc_redist.x64.exe'
        )
    if len(ort_packages) > 1:
        conflict_list = ', '.join(f'{k}=={v}' for k, v in sorted(ort_packages.items()))
        parts.append(
            f'检测到多个冲突的 ONNX Runtime 包同时安装（{conflict_list}），必须先卸载冲突包：'
            f'python -m pip uninstall -y {" ".join(sorted(ort_packages))}'
        )
    elif 'onnxruntime' in ort_packages:
        parts.append('当前仅安装了 CPU 版 onnxruntime，切换 GPU 前请先卸载：python -m pip uninstall -y onnxruntime')

    vendors = {g.get('vendor') for g in gpus}
    rec_devices = {g.get('recommended_device') for g in gpus}
    old_cuda_drivers = [g for g in gpus if g.get('driver_too_old_for_cuda12')]
    if old_cuda_drivers:
        drv = old_cuda_drivers[0].get('driver', '')
        parts.append(
            f'当前 Windows 10 NVIDIA 驱动版本为 {drv}（低于 CUDA 12 最低要求 527.41），'
            f'建议升级 NVIDIA 驱动后安装 "{skill_dir / "requirements-windows-gpu.txt"}"，'
            f'或直接改用免升级驱动的 DirectML GPU 加速：python -m pip install -r "{skill_dir / "requirements-windows-dml.txt"}"'
        )
    elif 'nvidia' in vendors or 'cuda' in rec_devices:
        req = skill_dir / 'requirements-windows-gpu.txt'
        parts.append(
            f'NVIDIA GPU 推荐安装 CUDA 12 运行时：python -m pip install -r "{req}"'
            f'（包含 rembg[gpu]>=2.0.89、onnxruntime-gpu>=1.21 与 nvidia-*-cu12，Windows 10 无需手装完整 CUDA Toolkit）；'
            f'若无法加载 CUDA 也可在 Windows 10 改用 DirectML：python -m pip install -r "{skill_dir / "requirements-windows-dml.txt"}"'
        )
    elif sys.platform == 'win32' and ('dml' in rec_devices or gpus):
        req = skill_dir / 'requirements-windows-dml.txt'
        parts.append(
            f'Windows 10 AMD/Intel GPU 请安装 DirectML 加速：python -m pip install -r "{req}"'
            f'（先卸载 onnxruntime 后安装 rembg>=2.0.89 onnxruntime-directml）'
        )
    elif 'rocm' in rec_devices:
        parts.append('Linux AMD GPU 请先卸载 onnxruntime 后安装：python -m pip install "rembg[rocm]>=2.0.89"')
    else:
        parts.append(
            '如需 NVIDIA GPU 加速，请先卸载 CPU 版 onnxruntime，再安装 rembg[gpu]>=2.0.89、onnxruntime-gpu>=1.21 及 nvidia-*-cu12 运行时；'
            'Windows 10 非 NVIDIA GPU 或老驱动可改用 onnxruntime-directml。'
        )
    return '；'.join(parts)


def _pb_varint(value):
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_bytes(field, data):
    if isinstance(data, str):
        data = data.encode('utf-8')
    return _pb_varint((field << 3) | 2) + _pb_varint(len(data)) + data


def _pb_int(field, value):
    return _pb_varint((field << 3) | 0) + _pb_varint(value)


def _tiny_conv_onnx_bytes():
    """Minimal valid ONNX 1x1 Conv model to verify CUDA/cuDNN/DirectML/ROCm execution."""
    def _value_info(name, dims):
        shape = b''.join(_pb_bytes(1, _pb_int(1, d)) for d in dims)
        tensor_type = _pb_int(1, 1) + _pb_bytes(2, shape)
        return _pb_bytes(1, name) + _pb_bytes(2, _pb_bytes(1, tensor_type))

    init_w = (
        b''.join(_pb_int(1, d) for d in (1, 1, 1, 1))
        + _pb_int(2, 1)
        + _pb_bytes(8, 'w')
        + _pb_bytes(9, struct.pack('<f', 1.0))
    )
    node = _pb_bytes(1, 'x') + _pb_bytes(1, 'w') + _pb_bytes(2, 'y') + _pb_bytes(4, 'Conv')
    graph = (
        _pb_bytes(1, node)
        + _pb_bytes(2, 'gpu_conv_smoke')
        + _pb_bytes(5, init_w)
        + _pb_bytes(11, _value_info('x', (1, 1, 2, 2)))
        + _pb_bytes(12, _value_info('y', (1, 1, 2, 2)))
    )
    return _pb_int(1, 7) + _pb_bytes(7, graph) + _pb_bytes(8, _pb_int(2, 13))


def probe_ort_provider(provider):
    """Instantiate and run a tiny Conv graph to verify a GPU provider truly initializes."""
    prepare_ort_gpu_runtime()
    import onnxruntime as ort

    ort.set_default_logger_severity(3)
    opts = build_ort_session_options(threads=0, providers=[provider])
    try:
        sess = ort.InferenceSession(_tiny_conv_onnx_bytes(), sess_options=opts, providers=[provider])
        active = list(sess.get_providers())
        if provider not in active:
            return False, active, f'ONNX Runtime 静默回退到 {", ".join(active)}，未成功加载 {provider}'
        out = sess.run(None, {'x': np.ones((1, 1, 2, 2), dtype=np.float32)})
        if not out or out[0].shape != (1, 1, 2, 2):
            return False, active, f'{provider} 冒烟测试输出异常'
        return True, active, None
    except Exception as exc:
        return False, [], str(exc)


def check_gpu_environment():
    """Return full GPU hardware & ONNX Runtime acceleration readiness diagnostics."""
    prepare_ort_gpu_runtime()
    gpus = detect_system_gpus()
    ort_pkgs = installed_ort_packages()
    win_build = _windows_build_number()
    vc_present = _windows_vc_runtime_present()
    old_drivers = [g for g in gpus if g.get('driver_too_old_for_cuda12')]
    info = {
        'platform': sys.platform,
        'machine': platform.machine(),
        'windows_build': win_build,
        'directml_supported_os': (win_build >= MIN_DIRECTML_WINDOWS_BUILD) if win_build is not None else None,
        'vc_runtime_present': vc_present,
        'hardware_gpus': gpus,
        'has_gpu_hardware': bool(gpus),
        'driver_warning': (
            f'Windows 10 NVIDIA 驱动 {old_drivers[0].get("driver")} 低于 CUDA 12 最低要求 527.41，建议升级驱动或改用 DirectML（requirements-windows-dml.txt）'
            if old_drivers else None
        ),
        'ort_packages': ort_pkgs,
        'package_conflict': len(ort_pkgs) > 1,
        'ort_version': None,
        'available_providers': [],
        'verified_gpu_providers': [],
        'active_provider': None,
        'recommended_device': 'cpu',
        'gpu_ready': False,
        'probe_errors': {},
        'fix_hint': None,
    }
    try:
        import onnxruntime as ort
        info['ort_version'] = getattr(ort, '__version__', None)
        available = list(ort.get_available_providers())
        info['available_providers'] = available
    except Exception as exc:
        info['probe_errors']['import'] = str(exc)
        info['fix_hint'] = gpu_setup_hint(gpus, ort_pkgs)
        return info

    candidates = [p for p in DISCRETE_GPU_PROVIDERS if p in available]
    if sys.platform == 'darwin' and 'CoreMLExecutionProvider' in available:
        candidates.append('CoreMLExecutionProvider')

    verified = []
    for provider in candidates:
        ok, _, err = probe_ort_provider(provider)
        if ok:
            verified.append(provider)
        elif err:
            info['probe_errors'][provider] = err

    info['verified_gpu_providers'] = verified
    discrete_verified = [p for p in verified if p in DISCRETE_GPU_PROVIDERS]
    provider_to_device = {
        'CUDAExecutionProvider': 'cuda',
        'ROCMExecutionProvider': 'rocm',
        'DmlExecutionProvider': 'dml',
        'CoreMLExecutionProvider': 'coreml',
    }
    if discrete_verified:
        top = discrete_verified[0]
        info['gpu_ready'] = True
        info['active_provider'] = top
        info['recommended_device'] = provider_to_device[top]
    elif verified and sys.platform == 'darwin':
        top = verified[0]
        info['gpu_ready'] = True
        info['active_provider'] = top
        info['recommended_device'] = provider_to_device[top]
    else:
        info['active_provider'] = 'CPUExecutionProvider' if 'CPUExecutionProvider' in available else None
        discrete_hw = [g for g in gpus if g.get('recommended_device') in ('cuda', 'dml', 'rocm')]
        if discrete_hw or info['package_conflict']:
            info['fix_hint'] = gpu_setup_hint(discrete_hw or gpus, ort_pkgs)
    return info


def select_ort_providers(device='auto'):
    prepare_ort_gpu_runtime()
    import onnxruntime as ort

    ort.set_default_logger_severity(3)
    available = ort.get_available_providers()
    explicit = {
        'cpu': ('CPUExecutionProvider',),
        'cuda': ('CUDAExecutionProvider', 'CPUExecutionProvider'),
        'dml': ('DmlExecutionProvider', 'CPUExecutionProvider'),
        'rocm': ('ROCMExecutionProvider', 'CPUExecutionProvider'),
        'coreml': ('CoreMLExecutionProvider', 'CPUExecutionProvider'),
    }
    if device == 'gpu':
        gpu_candidates = [p for p in DISCRETE_GPU_PROVIDERS if p in available]
        if not gpu_candidates and sys.platform == 'darwin' and 'CoreMLExecutionProvider' in available:
            gpu_candidates = ['CoreMLExecutionProvider']
        if not gpu_candidates:
            hint = gpu_setup_hint()
            raise RuntimeError(
                f'已要求 GPU 加速（--device gpu），但当前 ONNX Runtime 无可用 GPU 提供程序'
                f'（可用：{", ".join(available)}）。{hint}'
            )
        return [*gpu_candidates, 'CPUExecutionProvider']
    if device != 'auto':
        wanted = explicit[device]
        if wanted[0] != 'CPUExecutionProvider' and wanted[0] not in available:
            hint = gpu_setup_hint()
            raise RuntimeError(
                f'当前 ONNX Runtime 不支持 {wanted[0]}（可用：{", ".join(available)}）。{hint}'
            )
        return list(wanted)
    # Prefer discrete GPU backends when available. Skip CoreMLExecutionProvider in
    # auto mode because cold graph compilation on macOS adds ~10s+ per CLI run.
    providers = [p for p in DISCRETE_GPU_PROVIDERS if p in available]
    providers.append('CPUExecutionProvider')
    return providers


def build_ort_session_options(threads=0, providers=None):
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    if providers and 'DmlExecutionProvider' in providers:
        # DirectML requires sequential execution and disabled mem_pattern for stability.
        opts.enable_mem_pattern = False
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    if threads and threads > 0:
        opts.intra_op_num_threads = threads
        opts.inter_op_num_threads = min(2, threads)
    return opts


def _rembg_session_classes():
    from rembg.sessions import sessions_class

    return {cls.name(): cls for cls in sessions_class}


def _download_rembg_weights(session_type, resolved_name, model_file):
    if model_file.is_file():
        return model_file
    _safe_stderr(f'[rembg] 本地未找到模型 {resolved_name}，正在自动下载到 {model_file} ...')
    model_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        if hasattr(session_type, 'rembg_home'):
            downloaded = Path(session_type.download_models()).resolve()
        else:
            # rembg < 2.0.80 writes directly under $U2NET_HOME; aim it at models/<name>/ for unified layout.
            with patch.dict(os.environ, {'U2NET_HOME': str(model_file.parent)}):
                downloaded = Path(session_type.download_models()).resolve()
    except Exception as exc:
        extra = (
            f'也可手动下载 {BIREFNET_GENERAL_URL}（MD5: {BIREFNET_GENERAL_MD5}）'
            f'并保存为 {model_file}。'
            if resolved_name == 'birefnet-general' else ''
        )
        raise RuntimeError(
            f'自动下载 rembg 模型 {resolved_name} 失败：{exc}。{extra}'
            f'若处于完全离线环境，可传 --no-download-models 并改用 --mask 或 --backend grabcut。'
        ) from exc
    return downloaded


def load_rembg_session(model, *, device='auto', threads=0, download_models=True, session_cache=None):
    try:
        from rembg import new_session
        session_map = _rembg_session_classes()
    except (ImportError, OSError, SystemExit) as exc:
        hint = 'Windows 请安装本技能的 requirements-windows.txt 并检查 x64 Visual C++ 运行库。' if sys.platform == 'win32' else ''
        raise RuntimeError(f'无法加载 rembg 依赖。{hint} {exc}') from exc

    resolved_name, model_file = rembg_model_path(model)
    if resolved_name not in session_map:
        local_names = sorted(
            name for name, cls in session_map.items()
            if not (hasattr(cls, 'is_local') and not cls.is_local())
            and not (hasattr(cls, 'requires_credentials') and cls.requires_credentials())
        )
        raise RuntimeError(f'当前 rembg 版本不支持模型 {resolved_name!r}。可用本地模型：{", ".join(local_names)}')

    session_type = session_map[resolved_name]
    if hasattr(session_type, 'is_local') and not session_type.is_local():
        raise RuntimeError(f'模型 {resolved_name} 为远端云服务，本技能仅限本机推理；请改用本地 rembg 模型。')

    cache_key = (resolved_name, device, threads)
    if session_cache is not None and cache_key in session_cache:
        return session_cache[cache_key]

    if not model_file.is_file():
        if not download_models:
            extra = (
                f'，或手动下载 {BIREFNET_GENERAL_URL} 放置到该路径'
                if resolved_name == 'birefnet-general' else ''
            )
            raise RuntimeError(
                f'缺少本地模型 {model_file}。请去掉 --no-download-models 自动下载，'
                f'或执行 `python {Path(__file__).name} --prepare-model {resolved_name}` 预下载{extra}；'
                f'也可使用 --mask / --backend grabcut。'
            )
        model_file = _download_rembg_weights(session_type, resolved_name, model_file)

    try:
        providers = select_ort_providers(device)
    except Exception as exc:
        raise RuntimeError(f'初始化 ONNX Runtime 失败：{exc}') from exc

    supports_sess_opts = 'sess_opts' in inspect.signature(new_session).parameters

    def _create(chosen_providers):
        kw = {'providers': chosen_providers}
        if supports_sess_opts:
            kw['sess_opts'] = build_ort_session_options(threads, providers=chosen_providers)
        with patch.object(session_type, 'download_models', return_value=str(model_file.resolve())):
            if not supports_sess_opts and threads and threads > 0:
                with patch.dict(os.environ, {'OMP_NUM_THREADS': str(threads)}):
                    return new_session(resolved_name, **kw)
            return new_session(resolved_name, **kw)

    fallback_error = None
    try:
        session = _create(providers)
    except Exception as exc:
        if device == 'auto' and providers != ['CPUExecutionProvider']:
            fallback_error = str(exc)
            try:
                session = _create(['CPUExecutionProvider'])
            except Exception as cpu_exc:
                raise RuntimeError(f'加载 rembg 模型 {resolved_name} 失败：{cpu_exc}') from cpu_exc
        else:
            extra_hint = f' {gpu_setup_hint()}' if device in ('gpu', 'cuda', 'dml', 'rocm') else ''
            raise RuntimeError(
                f'加载 rembg 模型 {resolved_name} 失败。请检查模型 {model_file}，或使用 --mask。{exc}{extra_hint}'
            ) from exc

    actual_providers = list(
        session.inner_session.get_providers() if hasattr(session, 'inner_session') else providers
    )
    active_gpu_providers = [p for p in actual_providers if p in GPU_PROVIDERS]

    if device == 'gpu' and not active_gpu_providers:
        hint = gpu_setup_hint()
        raise RuntimeError(
            f'已要求 GPU 加速（--device gpu），但 ONNX Runtime 实际回退到了 {", ".join(actual_providers)}。'
            f'常见原因为缺少 CUDA/cuDNN 运行库或存在 CPU/GPU 版 onnxruntime 冲突。{hint}'
        )
    if device in ('cuda', 'dml', 'rocm', 'coreml') and providers[0] not in actual_providers:
        hint = gpu_setup_hint()
        raise RuntimeError(
            f'已要求使用 {providers[0]}，但 ONNX Runtime 实际回退到了 {", ".join(actual_providers)}。{hint}'
        )

    gpu_warning = None
    detected_gpus = []
    if active_gpu_providers:
        _safe_stderr(f'[rembg] GPU 加速已启用：{active_gpu_providers[0]}')
    elif device == 'auto':
        detected_gpus = [
            g for g in detect_system_gpus()
            if g.get('recommended_device') in ('cuda', 'dml', 'rocm')
        ]
        requested_gpu = [p for p in providers if p in GPU_PROVIDERS]
        if requested_gpu:
            detail = f'（错误：{fallback_error}）' if fallback_error else '（ONNX Runtime 静默回退到 CPU）'
            gpu_warning = (
                f'GPU 提供程序 {", ".join(requested_gpu)} 未能激活{detail}，当前已回退到 CPU。'
                f'{gpu_setup_hint(detected_gpus or None)}'
            )
            _safe_stderr(f'[rembg] 警告：{gpu_warning}')
        elif detected_gpus:
            gpu_names = ', '.join(g['name'] for g in detected_gpus)
            gpu_warning = (
                f'检测到本机 GPU（{gpu_names}），但当前环境仅启用了 CPUExecutionProvider。'
                f'{gpu_setup_hint(detected_gpus)}'
            )
            _safe_stderr(f'[rembg] 警告：{gpu_warning}')

    runtime_info = {
        'device_requested': device,
        'acceleration': 'gpu' if active_gpu_providers else 'cpu',
        'active_provider': actual_providers[0] if actual_providers else 'unknown',
        'detected_gpus': [g['name'] for g in detected_gpus] if detected_gpus else [],
        'gpu_warning': gpu_warning,
    }
    entry = (resolved_name, session, actual_providers, runtime_info)
    if session_cache is not None:
        session_cache[cache_key] = entry
    return entry


def prepare_rembg_models(model, *, vitmatte=False, vitmatte_model='small-distinctions-646'):
    model_name, target_file = rembg_model_path(model)
    try:
        session_map = _rembg_session_classes()
    except (ImportError, OSError, SystemExit) as exc:
        raise RuntimeError(f'无法加载 rembg 依赖：{exc}') from exc
    if model_name not in session_map:
        raise RuntimeError(f'当前 rembg 版本不支持模型 {model_name!r}')
    cls = session_map[model_name]
    if hasattr(cls, 'is_local') and not cls.is_local():
        raise RuntimeError(f'模型 {model_name} 为远端服务，不支持本地下载')
    model_path = _download_rembg_weights(cls, model_name, target_file)
    info = {'model': model_name, 'model_path': str(Path(model_path).resolve())}
    if vitmatte:
        try:
            from rembg.matting import _ViTMatteFiles
        except ImportError as exc:
            raise RuntimeError('当前 rembg 版本不支持 ViTMatte，请升级到 rembg>=2.0.80') from exc
        vm_path = _ViTMatteFiles.download_models(variant=vitmatte_model)
        info['vitmatte_model'] = vitmatte_model
        info['vitmatte_path'] = str(Path(vm_path).resolve())
    return info


def rembg_mask(image, model, *, device='auto', threads=0, download_models=True,
               post_process_mask=False, alpha_matting=False, am_fg=240, am_bg=10, am_erode=10,
               vitmatte=False, vitmatte_model='small-distinctions-646', session_cache=None):
    resolved_name, session, actual_providers, runtime_info = load_rembg_session(
        model, device=device, threads=threads, download_models=download_models, session_cache=session_cache,
    )
    from rembg import remove

    rgb = image.convert('RGB')
    try:
        remove_params = inspect.signature(remove).parameters
        kwargs = {'session': session, 'only_mask': True}
        if 'post_process_mask' in remove_params:
            kwargs['post_process_mask'] = post_process_mask
        mask = remove(rgb, **kwargs)
    except Exception as exc:
        raise RuntimeError(f'本地 rembg 抠图失败（{resolved_name}）。{exc}') from exc

    if not isinstance(mask, Image.Image) or mask.size != image.size:
        raise ValueError('本地 rembg 蒙版尺寸或格式不匹配')
    mask = mask.convert('L')

    refined_by = None
    if vitmatte:
        try:
            from rembg.matting import vitmatte_alpha
        except ImportError as exc:
            raise RuntimeError('ViTMatte 边缘精修需要 rembg>=2.0.80（建议安装 rembg[gpu]>=2.0.89 或 rembg[cpu]>=2.0.89）。') from exc
        vm_file = vitmatte_model_path(vitmatte_model)
        if not vm_file.is_file() and not download_models:
            raise RuntimeError(
                f'缺少 ViTMatte 模型 {vm_file}。请去掉 --no-download-models 自动下载，'
                f'或执行 `python {Path(__file__).name} --prepare-model {resolved_name} --vitmatte` 预下载。'
            )
        vm_kwargs = {
            'variant': vitmatte_model,
            'foreground_threshold': am_fg,
            'background_threshold': am_bg,
            'erode_size': am_erode,
        }
        vm_params = inspect.signature(vitmatte_alpha).parameters
        if 'providers' in vm_params:
            vm_kwargs['providers'] = actual_providers
        if 'sess_opts' in vm_params:
            vm_kwargs['sess_opts'] = build_ort_session_options(threads, providers=actual_providers)
        mask = vitmatte_alpha(rgb, mask, **vm_kwargs).convert('L')
        refined_by = f'vitmatte-{vitmatte_model}'
    elif alpha_matting:
        from rembg.bg import alpha_matting_cutout
        try:
            cutout = alpha_matting_cutout(rgb, mask, am_fg, am_bg, am_erode)
            mask = cutout.getchannel('A')
            refined_by = 'pymatting-cf'
        except ValueError:
            refined_by = 'pymatting-cf-skipped'

    mode = f'rembg-{resolved_name}'
    if mode.startswith(MODERN_SOFT_REMBG_PREFIXES) or vitmatte:
        # Suppress faint sigmoid noise (1-4/255) on clean backgrounds while keeping soft edges intact.
        mask = mask.point(lambda v: v if v > 4 else 0)

    meta = {
        'model': resolved_name,
        'device_requested': runtime_info['device_requested'],
        'acceleration': runtime_info['acceleration'],
        'active_provider': runtime_info['active_provider'],
        'providers': actual_providers,
        'post_process_mask': bool(post_process_mask),
        'alpha_matting': bool(alpha_matting),
        'vitmatte': refined_by if vitmatte else False,
        'matting_refiner': refined_by,
    }
    if runtime_info.get('detected_gpus'):
        meta['detected_gpus'] = runtime_info['detected_gpus']
    if runtime_info.get('gpu_warning'):
        meta['gpu_warning'] = runtime_info['gpu_warning']
    return mask, mode, meta


def local_mask(source, im, backend, model, rect, supplied, tmp, *,
               device='auto', threads=0, download_models=True, post_process_mask=False,
               alpha_matting=False, am_fg=240, am_bg=10, am_erode=10,
               vitmatte=False, vitmatte_model='small-distinctions-646', session_cache=None):
    size = im.size
    alpha = im.getchannel('A')
    if supplied:
        with Image.open(supplied) as m:
            if m.size != size:
                raise ValueError('蒙版尺寸须与按 EXIF 方向校正后的原图一致')
            # An alpha-only edited PNG or a grayscale mask are both supported.
            return (m.getchannel('A') if 'A' in m.getbands() else m.convert('L')), 'user-mask', {}
    if backend == 'auto':
        if alpha.getextrema()[0] <= 8:
            return alpha, 'source-alpha', {}
        return rembg_mask(
            im, model, device=device, threads=threads, download_models=download_models,
            post_process_mask=post_process_mask, alpha_matting=alpha_matting,
            am_fg=am_fg, am_bg=am_bg, am_erode=am_erode,
            vitmatte=vitmatte, vitmatte_model=vitmatte_model, session_cache=session_cache,
        )
    if backend == 'alpha':
        if alpha.getextrema()[0] == 255:
            raise ValueError('源图没有透明背景，不能使用 alpha 模式')
        return alpha, 'source-alpha', {}
    if backend == 'vision':
        if sys.platform != 'darwin' or not shutil.which('xcrun'):
            raise RuntimeError('Vision 需要 macOS 14+ 和 Xcode Command Line Tools')
        tool = tmp/'mask-tool'
        cmd = ['xcrun','clang','-fobjc-arc','-Wno-deprecated-declarations','-framework','Foundation','-framework','Vision','-framework','CoreImage','-framework','ImageIO','-framework','CoreGraphics',str(Path(__file__).with_name('macos_subject_mask.m')),'-o',str(tool)]
        subprocess.run(cmd, check=True, capture_output=True)
        oriented = tmp/'oriented.png'
        im.convert('RGB').save(oriented)
        result=tmp/'vision.png'
        run = subprocess.run([str(tool), str(oriented), str(result)], capture_output=True, text=True)
        if run.returncode:
            raise RuntimeError(f'Vision 无法取得轮廓。可换后端或使用 --mask。{run.stderr.strip()}')
        with Image.open(result) as m:
            if m.size != size: raise ValueError('Vision 蒙版尺寸不匹配')
            return m.convert('RGBA').getchannel('A'), 'macOS Vision', {}
    if backend == 'rembg':
        return rembg_mask(
            im, model, device=device, threads=threads, download_models=download_models,
            post_process_mask=post_process_mask, alpha_matting=alpha_matting,
            am_fg=am_fg, am_bg=am_bg, am_erode=am_erode,
            vitmatte=vitmatte, vitmatte_model=vitmatte_model, session_cache=session_cache,
        )
    if backend == 'grabcut':
        if not rect: raise ValueError('GrabCut 需要 --rect x y width height，使用原图像素坐标')
        try: import cv2
        except ImportError as exc: raise RuntimeError('GrabCut 需要本地 OpenCV: opencv-python-headless') from exc
        x,y,w,h=rect
        if min(x,y)<0 or min(w,h)<2 or x+w>size[0] or y+h>size[1] or w>=size[0] or h>=size[1]:
            raise ValueError('矩形应位于原图范围内、包含完整商品且留有背景')
        scale=min(1.0,1600/max(size)); reduced=im.convert('RGB').resize((round(size[0]*scale),round(size[1]*scale)),Image.Resampling.LANCZOS)
        bgr=cv2.cvtColor(np.array(reduced),cv2.COLOR_RGB2BGR)
        mask=np.zeros(bgr.shape[:2],np.uint8)
        cv2.grabCut(bgr,mask,(round(x*scale),round(y*scale),max(2,round(w*scale)),max(2,round(h*scale))),None,None,5,cv2.GC_INIT_WITH_RECT)
        mask=np.where((mask==cv2.GC_FGD)|(mask==cv2.GC_PR_FGD),255,0).astype('uint8')
        return Image.fromarray(mask).resize(size,Image.Resampling.LANCZOS), 'OpenCV GrabCut (rectangle)', {}
    raise ValueError('未知蒙版来源')


def palette_base(rgba, strength):
    """Keep the base curve used by existing source-bound palette recipes."""
    arr=np.array(rgba.convert('RGBA')); rgb=arr[:,:,:3].astype(np.float32)/255.; alpha=arr[:,:,3]
    solid=alpha>=240
    if solid.sum()<16: raise ValueError('蒙版中没有足够的不透明商品区域')
    y=rgb @ np.array([.2126,.7152,.0722],dtype=np.float32)
    med=float(np.median(y[solid])); target=.74
    gamma=float(np.clip(math.log(target)/math.log(max(.03,min(.97,med))),.48,1.0)) if med<target else 1.0
    gamma=max(.42,1+(gamma-1)*strength)
    # Lift luminance with a shared RGB ratio, protecting hue and saturation.
    target_y=np.power(y, gamma)
    ratio=target_y/np.maximum(y,1e-5)
    headroom=np.maximum(1.0,.98/np.maximum(rgb.max(2),1e-5))
    lifted=rgb*np.minimum(ratio,headroom)[:,:,None]
    # Retain contrast in dark printing as the surrounding stock brightens.
    guard=np.clip((y-.13)/.32,0,1)[:,:,None]
    lit=rgb+(lifted-rgb)*guard
    lum=lit @ np.array([.2126,.7152,.0722],dtype=np.float32)
    chroma=lit.max(2)-lit.min(2)
    sat=chroma/np.maximum(lit.max(2),1e-5)
    amount = .32*strength*(1-sat*.65)
    amount = amount[:,:,None]
    delta=(lit-lum[:,:,None])*amount
    safe_up=np.where(delta>0,(1-lit)/np.maximum(delta,1e-6),100)
    safe_dn=np.where(delta<0,lit/np.maximum(-delta,1e-6),100)
    limit=np.minimum(1,np.minimum(safe_up.min(2),safe_dn.min(2)))[:,:,None]
    result=np.clip(lit+delta*limit,0,1)
    # Edge pixels retain their colors; only fully opaque interior receives full adjustment.
    blend=np.clip((alpha.astype(np.float32)-16)/180,0,1)[:,:,None]
    arr[:,:,:3]=np.rint((rgb+(result-rgb)*blend)*255).astype('uint8')
    return Image.fromarray(arr), {'gamma': round(gamma, 3)}


def subject_pixels(alpha):
    """Use the same reliable foreground pixels for exposure and before/after stats."""
    solid = alpha >= 240
    if np.count_nonzero(solid) >= 16:
        return solid, False
    denser = alpha >= max(16, .9*int(alpha.max()))
    if np.count_nonzero(denser) < 16:
        raise ValueError('蒙版可用于测量的主体像素不足')
    return denser, True


def neutral_sample(image, mask, rect):
    x0, y0, x1, y1 = rect
    if not (0 <= x0 < x1 <= image.width and 0 <= y0 < y1 <= image.height):
        raise ValueError('中性取样框须在 EXIF 校正后的原图内，顺序为左、上、右、下')
    solid = np.asarray(mask.crop(rect)) >= 240
    if np.count_nonzero(solid) < max(16, .9*solid.size):
        raise ValueError('中性取样框须位于完全不透明的中性材质内，避开边缘')
    sample = np.median(np.asarray(image.crop(rect))[solid, :3], axis=0)
    if sample.min() < 45 or sample.max() >= 245 or np.ptp(sample) > .30*sample.max():
        raise ValueError('中性取样须为未过曝、非深影的白色或灰色材质')
    return sample


def exposure_gain(anchor, target, ceiling):
    """Solve the shoulder curve for an exposure anchor with protected highlights."""
    return float(np.clip(target*(1-anchor)/((1-target)*max(anchor, .01)), 1, ceiling))


def inferred_white_sample(rgb, pale, solid, size):
    """Estimate a small cast only when independent light areas agree."""
    candidates = rgb[pale]
    sample = np.median(candidates, axis=0)
    width, height = size
    maximum_spread = .045
    if max(size) >= 2.6*min(size):
        axis = int(width >= height)
        positions = np.nonzero(pale)[axis]
        span = max(size)
        front = candidates[positions < .20*span]
        back = candidates[positions >= .80*span]
        if min(len(front), len(back)) < max(20, len(candidates)*.07):
            return None
        first, last = np.median(front, axis=0), np.median(back, axis=0)
        if np.max(abs(first/first.max()-last/last.max())) >= .085:
            return None
        sample = (first+last)/2
        candidates = np.concatenate([front, back])
        if np.percentile(rgb[solid].max(axis=1), 90) < .59:
            maximum_spread = .085
    residual = candidates-candidates.mean(axis=1, keepdims=True)
    if .008 < np.ptp(sample) <= maximum_spread and np.max(np.std(residual, axis=0)) < .023:
        return sample*255
    return None


def adaptive_grade(rgba, strength, neutral):
    if not strength:
        return rgba, {}
    arr = np.array(rgba)
    alpha = arr[:, :, 3]
    solid, soft = subject_pixels(alpha)
    source = arr[:, :, :3].astype(np.float32)/255
    rgb = source
    peak = rgb.max(axis=2)
    chroma = peak-rgb.min(axis=2)
    luma = rgb @ LUMA_WEIGHTS
    pale = solid & (luma >= .35) & (chroma <= .10) & (peak < .96)
    white_stock = np.count_nonzero(pale) >= max(24, .08*np.count_nonzero(solid))
    inferred_neutral = inferred_white_sample(rgb, pale, solid, rgba.size) if (
        neutral is None and white_stock and not soft
    ) else None
    neutral_reference = neutral if neutral is not None else inferred_neutral
    if neutral_reference is not None:
        correction = min(strength, 1) if neutral is not None else min(strength, 1)*.60
        gains = np.power((neutral_reference @ LUMA_WEIGHTS)/neutral_reference, correction)
        balanced = (rgb*gains).astype(np.float32)
        if neutral is None:
            near_neutral = np.clip((.16-chroma)/.11, 0, 1)
            balanced = rgb + (balanced-rgb)*near_neutral[:, :, None]
        rgb = balanced/np.maximum(1, balanced.max(axis=2, keepdims=True))
        peak = rgb.max(axis=2)
        chroma = peak-rgb.min(axis=2)
        luma = rgb @ LUMA_WEIGHTS

    p90, p98 = np.percentile(peak[solid], [90, 98])
    deep_exposure = float(np.clip((.59-p90)/.16, 0, 1))
    gain = exposure_gain(max(p90, .86*p98), .84, 1.25 if soft else 3.5+.9*deep_exposure)
    colored = solid & (chroma > .105) & (luma > .16)
    color_gain = gain
    if not soft and np.count_nonzero(colored) >= max(24, .035*np.count_nonzero(solid)):
        color_mid, color_high = np.percentile(peak[colored], [72, 92])
        color_gain = exposure_gain(max(color_mid, .80*color_high), .83, 3.8+1.3*deep_exposure)
        color_gain = 1+(color_gain-1)*float(np.clip((.955-p90)/.13, 0, 1))
    white_gain = gain
    if white_stock and not soft:
        white_anchor = np.percentile(peak[pale], 72)
        white_gain = exposure_gain(white_anchor, .89, 4.4+1.0*deep_exposure)
        # Respect package whites with plenty of light already in the source.
        if p90 > .92:
            white_gain = 1+(white_gain-1)*float(np.clip((.98-p90)/.06, 0, 1))

    color_weight = np.clip((chroma-.065)/.16, 0, 1)
    white_weight = np.clip((.145-chroma)/.105, 0, 1)*np.clip((luma-.28)/.19, 0, 1)
    local_gain = ((gain+(color_gain-gain)*color_weight)*(1-white_weight)+white_gain*white_weight)**strength
    ink_guard = np.clip((luma-.085)/.26, 0, 1)
    lift = (local_gain/(1+(local_gain-1)*peak)-1)*ink_guard
    graded = rgb*(1+lift[:, :, None])
    vibrance = min(strength, 1.3)*.44*(1-1/max(color_gain, 1))
    graded_luma = graded @ LUMA_WEIGHTS
    saturation = chroma/np.maximum(peak, 1e-5)
    amount = vibrance * color_weight * (1-.75*saturation) * ink_guard
    delta = (graded-graded_luma[:, :, None])*amount[:, :, None]
    room = np.where(delta > 0, 1-graded, graded)/np.maximum(abs(delta), 1e-6)
    graded += delta*np.minimum(1, room.min(axis=2, keepdims=True))
    weight = np.clip((alpha.astype(np.float32)-16)/180, 0, 1) if soft else alpha > 0
    arr[:, :, :3] = np.rint(np.clip(source+(graded-source)*weight[:, :, None], 0, 1)*255).astype(np.uint8)
    measurements = {
        'highlight_p90': round(float(p90)*255, 1), 'highlight_p98': round(float(p98)*255, 1),
        'exposure_gain': round(gain**strength, 3), 'white_material_gain': round(white_gain**strength, 3),
        'colored_material_gain': round(color_gain**strength, 3), 'vibrance': round(vibrance, 3),
    }
    if neutral_reference is not None:
        measurements.update(neutral_sample=np.round(neutral_reference, 1).tolist(),
                            neutral_gains=np.round(gains, 4).tolist(),
                            neutral_source='manual' if neutral is not None else 'near-neutral-stock')
    return Image.fromarray(arr), measurements


def sharpen_interior(image, sharpness, *, reference_palette=False):
    if not sharpness:
        return image
    arr = np.array(image)
    before = arr[:, :, :3].astype(np.int16)
    rgb = image.convert('RGB')
    if reference_palette:
        boosted = ImageEnhance.Sharpness(rgb).enhance(1+sharpness)
    else:
        boosted = rgb.filter(ImageFilter.UnsharpMask(radius=.8, percent=round(80*sharpness), threshold=3))
    limit = 8 if reference_palette else 6
    delta = np.clip(np.asarray(boosted, dtype=np.int16)-before, -limit, limit)
    safe = np.asarray(image.getchannel('A').filter(ImageFilter.MinFilter(5 if reference_palette else 7))) >= 250
    arr[:, :, :3] = np.clip(before + delta*safe[:, :, None], 0, 255).astype(np.uint8)
    return Image.fromarray(arr)


def tone_measurements(raw, enhanced):
    """Measure source and exported tone over the same opaque subject pixels."""
    solid, soft = subject_pixels(np.asarray(raw.getchannel('A')))
    stats = {}
    for name, image in [('before', raw), ('after', enhanced)]:
        colors = np.asarray(image)[solid, :3]
        stats['median_luma_'+name] = round(float(np.median(colors @ LUMA_WEIGHTS)), 1)
        stats['median_chroma_'+name] = round(float(np.median(np.ptp(colors, axis=1))), 1)
    return {**stats, 'measurement_region': 'high-alpha' if soft else 'opaque'}


def load_recipe(source_sha, explicit_path):
    """Resolve a recipe for the exact source, preferring a caller's explicit choice."""
    candidates = [explicit_path] if explicit_path else sorted(
        (Path(__file__).resolve().parents[1] / 'examples').glob('*.json')
    )
    for path in candidates:
        recipe = json.loads(path.read_text(encoding='utf-8-sig'))
        if (
            isinstance(recipe, dict)
            and recipe.get('source_sha256') == source_sha
            and (explicit_path or recipe.get('auto_apply') is True)
        ):
            return recipe, path
    if explicit_path:
        raise ValueError('精修配方与本张原图的 SHA-256 不匹配')
    return {}, None


def collect_sources(raw_sources):
    resolved = []
    batch_mode = len(raw_sources) > 1
    for item in raw_sources:
        path = item.expanduser().resolve(strict=True)
        if path.is_dir():
            batch_mode = True
            children = sorted(
                child for child in path.iterdir()
                if child.is_file() and child.suffix.lower() in IMAGE_EXTENSIONS
            )
            if not children:
                raise ValueError(f'目录中没有可处理的图片文件：{path}')
            resolved.extend(children)
        else:
            resolved.append(path)
    return resolved, batch_mode


def process_single(source, out, a, *, session_cache=None):
    if out.exists():
        raise ValueError(f'输出目录已存在，不能覆盖：{out}')
    sha = hashlib.sha256(source.read_bytes()).hexdigest()
    recipe, recipe_path = load_recipe(sha, a.finish_recipe)
    outline = recipe.get('outline')
    samples = recipe.get('palette') if a.strength else None
    fringe = recipe.get('decontaminate_px', 0)
    if type(fringe) not in (int, float) or not 0 <= fringe <= 3:
        raise ValueError('decontaminate_px 须介于 0 和 3 之间')
    if not a.finish_recipe and (a.mask or a.backend != 'auto'):
        # Keep the matched color treatment when the caller supplies a new silhouette.
        outline, fringe = None, 0
    if outline is not None and a.mask:
        raise ValueError('精修轮廓和 --mask 只能选用一项')

    im, color_space = source_rgba(source)
    rembg_meta = {}
    if outline is not None:
        mask, mode = outline_mask(im.size, outline), 'source-traced-outline'
    else:
        with tempfile.TemporaryDirectory(prefix='local-product-') as d:
            mask, mode, rembg_meta = local_mask(
                source, im, a.backend, a.model, a.rect, a.mask, Path(d),
                device=a.device, threads=a.threads, download_models=a.download_models,
                post_process_mask=a.post_process_mask, alpha_matting=a.alpha_matting,
                am_fg=a.am_fg, am_bg=a.am_bg, am_erode=a.am_erode,
                vitmatte=a.vitmatte, vitmatte_model=a.vitmatte_model,
                session_cache=session_cache,
            )

    edge_review = {}
    uses_soft_matting = bool(rembg_meta.get('vitmatte') or rembg_meta.get('alpha_matting'))
    modern_soft_rembg = mode.startswith(MODERN_SOFT_REMBG_PREFIXES)
    coarse_auto_model = mode in COARSE_GUIDED_MODELS
    guided_edge = (
        outline is None
        and not uses_soft_matting
        and (a.edge_mode == 'guided' or (a.edge_mode == 'auto' and coarse_auto_model))
    )
    if guided_edge:
        try:
            mask, edge_review = refine_product_mask(im, mask, recover_caps=not a.no_cap_recovery)
        except ImportError as exc:
            if a.edge_mode == 'guided':
                raise ValueError('原照引导修边需要本地 OpenCV：opencv-python-headless') from exc
            edge_review = {'contour_refined': False, 'cap_check': 'opencv-unavailable'}

    refined = edge_review.get('contour_refined', False)
    fringe_fix_depth = None
    white_fringe_review = None
    if outline is None and mode not in ('source-alpha', 'user-mask') and not getattr(a, 'no_white_fringe_trim', False):
        try:
            mask, fringe_fix_depth, white_fringe_review = trim_white_bg_dark_fringe(im, mask)
        except ImportError:
            fringe_fix_depth = None
            white_fringe_review = {'applied': False, 'reason': 'opencv-unavailable'}

    opaque_edge = (
        a.edge_mode == 'opaque'
        or (a.edge_mode == 'auto' and mode.startswith('OpenCV GrabCut'))
    )
    if a.matte_blackpoint or a.matte_whitepoint != 255:
        low, high = a.matte_blackpoint, a.matte_whitepoint
        mask = mask.point([max(0, min(255, round((v-low)*255/(high-low)))) for v in range(256)])
    if a.contract:
        mask = mask.filter(ImageFilter.MinFilter(2*a.contract+1))
    if a.feather:
        mask = mask.filter(ImageFilter.GaussianBlur(a.feather))
    if opaque_edge and outline is None:
        mask = antialias_opaque_mask(mask)

    supplied_alpha = mode in ('source-alpha', 'user-mask')
    bbox = (mask.getbbox() if outline is not None or supplied_alpha or opaque_edge or refined
            else mask.point(lambda x: 255 if x > 8 else 0).getbbox())
    if not bbox or mask.getextrema()[1] < (16 if supplied_alpha else 128):
        raise ValueError('未检测到有效商品蒙版')
    if any(mask.getpixel(pt) > 8 for pt in ((0, 0), (im.width-1, 0), (0, im.height-1), (im.width-1, im.height-1))):
        raise ValueError('蒙版触及画布角落，可能残留背景；请修正蒙版')

    neutral = neutral_sample(im, mask, tuple(a.neutral_rect)) if a.strength and a.neutral_rect else None
    im.putalpha(mask)
    raw = im.crop(bbox)
    points = [(x-bbox[0], y-bbox[1], radius) for x, y, radius in a.stain_point]
    cleaned, retouch = clean_surface(raw, points, automatic=not a.keep_stains)
    for key in ('regions', 'unrepaired_regions'):
        retouch[key] = [[l+bbox[0], t+bbox[1], r+bbox[0], b+bbox[1]]
                        for l, t, r, b in retouch.get(key, [])]
    retouch['unmatched_points'] = [[x+bbox[0], y+bbox[1], radius]
                                   for x, y, radius in retouch.get('unmatched_points', [])]

    tone = {
        'method': 'adaptive' if a.strength else 'preserve-exposure-and-color',
        'strength': a.strength, 'sharpness': a.sharpness, 'alpha_unchanged': True,
    }
    if samples is not None and neutral is None:
        enhanced, grade = palette_base(cleaned, a.strength)
    else:
        enhanced, grade = adaptive_grade(cleaned, a.strength, neutral)
    tone.update(grade)
    enhanced = sharpen_interior(enhanced, a.sharpness, reference_palette=samples is not None and neutral is None)
    if samples is not None:
        enhanced = palette_grade(cleaned, samples, bbox[:2], enhanced)
        tone.update(method='reference-palette', samples=len(samples))

    decontaminate_method = 'none'
    soft_decontaminate = (
        not fringe
        and mode != 'source-alpha'
        and not opaque_edge
        and not refined
        and (a.decontaminate or uses_soft_matting or (a.edge_mode == 'auto' and modern_soft_rembg))
    )
    recover_edge = (opaque_edge or refined) and not fringe and mode != 'source-alpha'
    if fringe:
        enhanced = remove_fringe(enhanced, fringe)
        decontaminate_method = 'recipe-fringe'
    elif soft_decontaminate:
        enhanced = decontaminate_soft_edge(enhanced)
        decontaminate_method = 'pymatting-ml'
    elif recover_edge:
        enhanced = decontaminate_opaque_edge(enhanced)
        decontaminate_method = 'opaque-2px'
    if fringe_fix_depth is not None:
        fringe_crop = fringe_fix_depth[bbox[1]:bbox[3], bbox[0]:bbox[2]]
        enhanced = recover_retracted_edge_rgb(enhanced, fringe_crop)

    tone.update(tone_measurements(raw, enhanced))
    # Preserve the source orientation in the native master. Both square exports share the adjusted layer.
    angle = a.rotate if a.rotate is not None else (0.0 if a.keep_tilt else alignment_angle(raw.getchannel('A')))
    trans, target_size, scale = fit_canvas(enhanced, a.size, a.fill, a.upscale_limit, angle)
    white = Image.new('RGB', trans.size, 'white')
    white.paste(trans, mask=trans.getchannel('A'))
    dark = Image.new('RGB', trans.size, (48, 48, 48))
    dark.paste(trans, mask=trans.getchannel('A'))

    out.mkdir(parents=True, exist_ok=False)
    mask.save(out/'mask.png')
    icc_profile = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()
    for name, image in (
        ('native_original_rgba', raw), ('native_enhanced_rgba', enhanced),
        ('transparent', trans), ('white', white), ('preview_dark', dark),
    ):
        image.save(out/f'{name}.png', icc_profile=icc_profile)

    report = {
        'source': str(source), 'source_sha256': sha, 'source_size': list(im.size),
        'subject_bbox': list(bbox), 'mask_backend': mode,
        'contract_px': a.contract, 'feather_px': a.feather,
        'matte_blackpoint': a.matte_blackpoint, 'matte_whitepoint': a.matte_whitepoint,
        'tone': tone, 'canvas': a.size, 'actual_subject_px': list(target_size),
        'upscale_ratio': round(scale, 3), 'review_status': '待人工复核',
        'note': '须核对文字、局部精修、商品方向及包装边缘。插值不可创造细节。',
    }
    report['framing'] = {
        'target_fill': a.fill, 'actual_fill': round(max(target_size)/a.size, 4),
        'rotation_degrees': angle,
        'rotation_mode': 'manual' if a.rotate is not None else ('preserve' if a.keep_tilt else 'auto'),
    }
    report['retouch'] = retouch
    report['color_space'] = color_space
    report['edge'] = {
        'mode': 'guided' if refined else ('opaque' if opaque_edge else 'preserve'),
        'antialias_applied': refined or (opaque_edge and outline is None),
        'edge_rgb_recovery_radius_px': 2 if recover_edge else fringe,
        'decontaminate_method': decontaminate_method,
        **edge_review,
    }
    if white_fringe_review is not None:
        report['edge']['white_bg_dark_fringe'] = white_fringe_review
    if rembg_meta:
        report['rembg'] = rembg_meta
    if neutral is not None:
        tone['neutral_rect'] = a.neutral_rect
    if recipe_path:
        report.update(finish_recipe=str(recipe_path.resolve()), decontaminate_px=fringe)
    (out/'review.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    summary = {
        'transparent': str(out/'transparent.png'), 'white': str(out/'white.png'),
        'native': str(out/'native_enhanced_rgba.png'), 'mask': str(out/'mask.png'),
        'review': '待人工复核', 'method': mode, 'tone': tone,
    }
    if rembg_meta:
        summary['acceleration'] = rembg_meta.get('acceleration')
        summary['provider'] = rembg_meta.get('active_provider')
        if rembg_meta.get('gpu_warning'):
            summary['gpu_warning'] = rembg_meta['gpu_warning']
    return summary


def main():
    p = argparse.ArgumentParser(description='基于 rembg 的本机高精度抠图、可控修边与非生成式提亮调色。')
    p.add_argument('source', nargs='*', type=Path, help='原图文件或图片目录（传多个文件或目录时启用批量会话复用）')
    p.add_argument('--out', type=Path, help='输出目录（单图直接写入该目录，批量写入其下子目录）')
    p.add_argument('--backend', choices=['auto', 'alpha', 'rembg', 'vision', 'grabcut'], default='auto',
                   help='auto 优先保留透明通道，其次使用固定 rembg 模型（birefnet-general，缺少权重时自动下载）')
    p.add_argument('--model', default=DEFAULT_REMBG_MODEL,
                   help='rembg 模型名称；默认固定为 birefnet-general')
    p.add_argument('--device', choices=['auto', 'gpu', 'cpu', 'cuda', 'dml', 'rocm', 'coreml'], default='auto',
                   help='ONNX Runtime 推理设备；auto 自动选用 CUDA/ROCm/DirectML 或 CPU；gpu 强制要求启用 GPU 加速')
    p.add_argument('--check-gpu', action='store_true',
                   help='检测本机 GPU 硬件与 ONNX Runtime GPU 加速可用性（含实际算子冒烟测试）后退出')
    p.add_argument('--threads', type=int, default=0, help='ONNX Runtime CPU 线程数，0 为自动')
    p.add_argument('--download-models', dest='download_models', action='store_true', default=True,
                   help='本地缺少模型时自动下载（默认开启）')
    p.add_argument('--no-download-models', dest='download_models', action='store_false',
                   help='禁用自动下载，仅使用本地已有权重（离线严格模式）')
    p.add_argument('--prepare-model', nargs='?', const=DEFAULT_REMBG_MODEL, metavar='MODEL',
                   help='仅预先下载并校验指定 rembg 模型权重后退出（默认 birefnet-general）')
    p.add_argument('--post-process-mask', action='store_true', help='启用 rembg 形态学平滑后处理')
    p.add_argument('--alpha-matting', action='store_true', help='启用 rembg PyMatting 精细抠边（适合毛边或旧模型）')
    p.add_argument('--am-fg', type=int, default=240, help='Alpha Matting / ViTMatte 前景阈值 (0-255)')
    p.add_argument('--am-bg', type=int, default=10, help='Alpha Matting / ViTMatte 背景阈值 (0-255)')
    p.add_argument('--am-erode', type=int, default=10, help='Alpha Matting / ViTMatte 腐蚀半径')
    p.add_argument('--vitmatte', action='store_true', help='使用 rembg ViTMatte 神经网络精细化半透明/细节边缘')
    p.add_argument('--vitmatte-model', choices=VITMATTE_VARIANTS, default='small-distinctions-646',
                   help='ViTMatte 权重变体')
    p.add_argument('--decontaminate', action='store_true', help='使用 PyMatting 恢复半透明边缘真实前景色、去背景色边')
    p.add_argument('--mask', type=Path, help='人工修正的同尺寸灰度或 RGBA 蒙版 PNG')
    p.add_argument('--finish-recipe', type=Path, help='指定原图专用精修 JSON；默认按原图 SHA-256 查找内置配方')
    p.add_argument('--rect', type=int, nargs=4, metavar=('X', 'Y', 'WIDTH', 'HEIGHT'))
    p.add_argument('--neutral-rect', type=int, nargs=4, metavar=('LEFT', 'TOP', 'RIGHT', 'BOTTOM'),
                   help='以原图中确认是白色或灰色的材质为偏色取样')
    p.add_argument('--edge-mode', choices=['auto', 'preserve', 'opaque', 'guided'], default='auto',
                   help='auto 对现代软边模型保留高精度透明过渡并去溢色，对粗蒙版用原照修边；guided 显式按原照修边；preserve 保留灰度过渡')
    p.add_argument('--no-cap-recovery', action='store_true', help='关闭软管端部补全，保留原照引导修边')
    p.add_argument('--no-white-fringe-trim', action='store_true',
                   help='关闭纯白底二次抠图的暗灰残边自动检测与局部法向内收')
    p.add_argument('--contract', type=int, default=0, help='蒙版向内收缩像素；默认 0，防止缺边')
    p.add_argument('--feather', type=float, default=0, help='蒙版羽化半径；默认 0')
    p.add_argument('--matte-blackpoint', type=int, default=0, help='低于此 alpha 阈值的背景设透明；默认不处理')
    p.add_argument('--matte-whitepoint', type=int, default=255, help='高于此 alpha 阈值的像素设不透明；默认不处理')
    p.add_argument('--strength', type=float, default=1.0, help='调色强度 0–1.5，0 保留原色')
    p.add_argument('--sharpness', type=float, default=.25, help='安全范围内的细节增强 0–1，0 关闭')
    p.add_argument('--size', type=int, default=1440)
    p.add_argument('--fill', type=float, default=.96)
    tilt = p.add_mutually_exclusive_group()
    tilt.add_argument('--keep-tilt', action='store_true', help='保留有意摆放的倾斜角度')
    tilt.add_argument('--rotate', type=float, help='指定输出旋转角度，逆时针为正')
    p.add_argument('--keep-stains', action='store_true', help='关闭自动污迹清理')
    p.add_argument('--stain-point', action='append', default=[], type=int, nargs=3, metavar=('X', 'Y', 'RADIUS'),
                   help='确认的污点位置和搜索半径，使用 EXIF 校正后的原图坐标，可重复')
    p.add_argument('--upscale-limit', type=float, default=2.0, help='插值放大上限 1–3 倍；不创造原图细节')
    a = p.parse_args()

    if a.check_gpu:
        info = check_gpu_environment()
        print(json.dumps(info, ensure_ascii=sys.platform == 'win32', indent=2))
        return

    if a.prepare_model is not None:
        try:
            info = prepare_rembg_models(a.prepare_model if a.model is None else a.model,
                                        vitmatte=a.vitmatte, vitmatte_model=a.vitmatte_model)
        except RuntimeError as exc:
            p.error(str(exc))
        print(json.dumps(info, ensure_ascii=sys.platform == 'win32'))
        return

    if not a.source or not a.out:
        p.error('请提供原图路径和 --out 输出目录（或使用 --prepare-model 预下载权重）')
    if (not 0 <= a.contract <= 8 or not 0 <= a.feather <= 5
            or not 0 <= a.matte_blackpoint < a.matte_whitepoint <= 255
            or not 0 <= a.strength <= 1.5 or not 0 <= a.sharpness <= 1
            or not 256 <= a.size <= 4096 or not .3 <= a.fill <= .98
            or not 1 <= a.upscale_limit <= 3
            or (a.rotate is not None and not -180 <= a.rotate <= 180)
            or not 0 <= a.am_bg < a.am_fg <= 255 or not 0 <= a.am_erode <= 64
            or a.threads < 0):
        p.error('参数超出允许范围')

    try:
        sources, batch_mode = collect_sources(a.source)
    except (OSError, ValueError) as exc:
        p.error(str(exc))

    out_root = a.out.expanduser().absolute()
    session_cache = {}
    if not batch_mode:
        try:
            summary = process_single(sources[0], out_root, a, session_cache=session_cache)
        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
            p.error(str(exc))
        print(json.dumps(summary, ensure_ascii=sys.platform == 'win32'))
        return

    if a.mask or a.finish_recipe:
        p.error('批量模式不支持全局 --mask 或 --finish-recipe，请对单张图片单独指定')
    if out_root.exists() and not out_root.is_dir():
        p.error('批量模式的 --out 须为目录')

    t0 = time.monotonic()
    used_names = set()
    results = []
    for src in sources:
        stem = src.stem
        candidate = stem
        index = 2
        while candidate in used_names or (out_root/candidate).exists():
            candidate = f'{stem}_{index}'
            index += 1
        used_names.add(candidate)
        try:
            summary = process_single(src, out_root/candidate, a, session_cache=session_cache)
        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
            p.error(f'处理 {src} 失败：{exc}')
        results.append(summary)
    print(json.dumps({
        'batch': True,
        'count': len(results),
        'elapsed_seconds': round(time.monotonic() - t0, 2),
        'results': results,
    }, ensure_ascii=sys.platform == 'win32'))


if __name__ == '__main__':
    main()
