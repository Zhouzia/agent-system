"""Windows current-user encryption for saved API keys."""

import ctypes
from ctypes import wintypes
import os


class CredentialError(ValueError):
    pass


class DataBlob(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]


def normalize_api_key(value):
    if not isinstance(value, str):
        raise CredentialError('API Key 必须为文本')
    value = value.strip()
    if value.lower().startswith('bearer '):
        value = value[7:].strip()
    if not 8 <= len(value) <= 512 or any(not 33 <= ord(char) <= 126 for char in value):
        raise CredentialError('请粘贴完整的 API Key，密钥内部不能包含空格或换行')
    return value


def _transform(data, protect):
    if os.name != 'nt':
        raise CredentialError('直接保存 API Key 需要 Windows。也可通过环境变量配置密钥。')
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    function = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    function.argtypes = [ctypes.POINTER(DataBlob), wintypes.LPCWSTR if protect else ctypes.c_void_p,
                         ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                         ctypes.POINTER(DataBlob)]
    function.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source = DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    destination = DataBlob()
    try:
        # Disable DPAPI dialogs and keep the default current-user scope.
        if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(destination)):
            action = '加密' if protect else '读取'
            raise CredentialError(f'Windows 无法{action} API Key，请在当前 Windows 用户下运行调度服务')
        return ctypes.string_at(destination.data, destination.size)
    finally:
        ctypes.memset(buffer, 0, len(data))
        if destination.data:
            ctypes.memset(destination.data, 0, destination.size)
            kernel.LocalFree(destination.data)


def protect_api_key(value):
    return _transform(normalize_api_key(value).encode('ascii'), protect=True)


def read_api_key(value):
    try:
        return normalize_api_key(_transform(value, protect=False).decode('ascii'))
    except UnicodeError as exc:
        raise CredentialError('已保存的 API Key 无法读取，请重新填写') from exc
