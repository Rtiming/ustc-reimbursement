"""当前用户限定的Windows命名管道；认证载荷只经过内存，不接任意命令。"""
import ctypes
from ctypes import wintypes as wt
import json
import os
import struct
import threading
import time

MAX_FRAME = 32768
ERROR_NO_DATA = 232
ERROR_PIPE_CONNECTED = 535


class PipeError(RuntimeError):
    pass


def _api():
    if os.name!='nt': raise PipeError('windows_required')
    api=ctypes.WinDLL('kernel32',use_last_error=True)
    signatures={
        'CreateNamedPipeW':([wt.LPCWSTR,wt.DWORD,wt.DWORD,wt.DWORD,wt.DWORD,wt.DWORD,wt.DWORD,ctypes.c_void_p],wt.HANDLE),
        'ConnectNamedPipe':([wt.HANDLE,ctypes.c_void_p],wt.BOOL),
        'DisconnectNamedPipe':([wt.HANDLE],wt.BOOL),
        'CreateFileW':([wt.LPCWSTR,wt.DWORD,wt.DWORD,ctypes.c_void_p,wt.DWORD,wt.DWORD,wt.HANDLE],wt.HANDLE),
        'WaitNamedPipeW':([wt.LPCWSTR,wt.DWORD],wt.BOOL),
        'GetNamedPipeServerProcessId':([wt.HANDLE,ctypes.POINTER(wt.ULONG)],wt.BOOL),
        'PeekNamedPipe':([wt.HANDLE,ctypes.c_void_p,wt.DWORD,ctypes.c_void_p,ctypes.POINTER(wt.DWORD),ctypes.c_void_p],wt.BOOL),
        'ReadFile':([wt.HANDLE,ctypes.c_void_p,wt.DWORD,ctypes.POINTER(wt.DWORD),ctypes.c_void_p],wt.BOOL),
        'WriteFile':([wt.HANDLE,ctypes.c_void_p,wt.DWORD,ctypes.POINTER(wt.DWORD),ctypes.c_void_p],wt.BOOL),
        'CloseHandle':([wt.HANDLE],wt.BOOL),
        'FlushFileBuffers':([wt.HANDLE],wt.BOOL),
    }
    for name,(args,result) in signatures.items():
        getattr(api,name).argtypes=args;getattr(api,name).restype=result
    return api


def _valid_handle(handle):
    return bool(handle) and handle!=ctypes.c_void_p(-1).value


def _read(api,handle,count,deadline):
    result=bytearray()
    while len(result)<count:
        if time.monotonic()>=deadline: raise PipeError('auth_transport_timeout')
        available=wt.DWORD()
        if not api.PeekNamedPipe(handle,None,0,None,ctypes.byref(available),None): raise PipeError('auth_pipe_disconnected')
        if not available.value:
            time.sleep(.01);continue
        size=min(available.value,count-len(result));buffer=ctypes.create_string_buffer(size);received=wt.DWORD()
        if not api.ReadFile(handle,buffer,size,ctypes.byref(received),None): raise PipeError('auth_pipe_disconnected')
        result.extend(buffer.raw[:received.value])
    return bytes(result)


def read_message(api,handle,deadline):
    size=struct.unpack('<I',_read(api,handle,4,deadline))[0]
    if not 0<size<=MAX_FRAME: raise PipeError('invalid_auth_frame')
    try: return json.loads(_read(api,handle,size,deadline).decode('utf-8'))
    except (ValueError,UnicodeError): raise PipeError('invalid_auth_frame') from None


def write_message(api,handle,value):
    body=json.dumps(value,ensure_ascii=True,allow_nan=False).encode('ascii')
    if len(body)>MAX_FRAME: raise PipeError('invalid_auth_frame')
    frame=struct.pack('<I',len(body))+body;written=wt.DWORD()
    if not api.WriteFile(handle,frame,len(frame),ctypes.byref(written),None) or written.value!=len(frame):
        raise PipeError('auth_pipe_disconnected')


def call(name,server_pid,packet,timeout=20):
    if not isinstance(name,str) or not name.startswith('\\\\.\\pipe\\ustc-reimbursement-auth-'):
        raise PipeError('invalid_auth_pipe')
    api=_api()
    deadline=time.monotonic()+2
    while True:
        handle=None
        if api.WaitNamedPipeW(name,100):
            handle=api.CreateFileW(name,0xC0000000,0,None,3,0,None)
            if _valid_handle(handle):break
        if ctypes.get_last_error() not in [2,121,231,233] or time.monotonic()>=deadline:
            raise PipeError('auth_pipe_unavailable')
        # 服务端收回上一连接并重建实例的短暂间隙；此时尚未写任何认证载荷。
        time.sleep(.01)
    try:
        observed=wt.ULONG()
        if not api.GetNamedPipeServerProcessId(handle,ctypes.byref(observed)) or observed.value!=server_pid:
            raise PipeError('auth_pipe_identity_mismatch')
        write_message(api,handle,packet)
        return read_message(api,handle,time.monotonic()+timeout)
    finally:
        api.CloseHandle(handle)


class AuthPipeServer:
    def __init__(self,name,callback):
        from platform_runtime import _security_api,current_user_sid
        self.api=_api();self.name=name;self.callback=callback;self.running=True;self.ready=False;self.handle=None
        _,_,self.adv,self.kernel=_security_api()
        self.descriptor=ctypes.c_void_p()
        sddl='D:P'+''.join('(A;;GA;;;'+sid+')' for sid in [current_user_sid(),'SY','BA'])
        if not self.adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl,1,ctypes.byref(self.descriptor),None):
            raise PipeError('auth_pipe_acl_unavailable')
        class Security(ctypes.Structure):
            _fields_=[('length',wt.DWORD),('descriptor',ctypes.c_void_p),('inherit',wt.BOOL)]
        self.security=Security(ctypes.sizeof(Security),self.descriptor,False)
        try: self._create()
        except Exception:
            self.kernel.LocalFree(self.descriptor)
            raise
        self.thread=threading.Thread(target=self._serve,daemon=True)
        self.thread.start()

    def _create(self):
        # FIRST_PIPE_INSTANCE防止同名占位；PIPE_REJECT_REMOTE_CLIENTS不开放远程入口。
        handle=self.api.CreateNamedPipeW(self.name,0x00000003|0x00080000,0x00000008,1,65536,65536,2000,ctypes.byref(self.security))
        if not _valid_handle(handle): raise PipeError('auth_pipe_create_failed')
        self.handle=handle
        # 同步Connect挂起后同句柄的安全描述符查询也可能等待；先回读ACL再监听。
        self.private_acl=self._read_private_acl()
        if not self.private_acl:
            self.api.CloseHandle(handle);self.handle=None
            raise PipeError('auth_pipe_acl_unverified')
        self.ready=True

    def _exchange(self, handle):
        """只处理当前已连接的请求。交付给回调后即使回信失败，也保留结果未知。"""
        packet = None
        dispatched = False
        try:
            packet = read_message(self.api, handle, time.monotonic() + 5)
            dispatched = True
            result = self.callback(packet)
            write_message(self.api, handle, result)
            self.api.FlushFileBuffers(handle)
        except Exception:
            try:
                write_message(self.api, handle, {
                    'ok': False,
                    'state': 'auth_result_unknown' if dispatched else 'auth_transport_failed',
                    'login_submitted': None if dispatched else False,
                })
                self.api.FlushFileBuffers(handle)
            except Exception:
                pass
        finally:
            if isinstance(packet, dict):
                packet.clear()

    def _serve(self):
        try:
            while self.running:
                handle = self.handle
                connected = self.api.ConnectNamedPipe(handle, None)
                error = 0 if connected else ctypes.get_last_error()
                if not connected and error not in (ERROR_PIPE_CONNECTED, ERROR_NO_DATA):
                    break
                self.ready = False
                # 客户端可能在监听线程接手前已经断开。此时只清理连接，不读写、不派发。
                # https://learn.microsoft.com/en-us/windows/win32/api/namedpipeapi/nf-namedpipeapi-connectnamedpipe
                if self.running and error != ERROR_NO_DATA:
                    self._exchange(handle)
                if not self.api.DisconnectNamedPipe(handle) or not self.running:
                    break
                # 继续使用同一实例，每次重新监听前核对访问权限。
                self.private_acl = self._read_private_acl()
                if not self.private_acl:
                    break
                self.ready = True
        finally:
            self.ready = False
            if self.handle:
                self.api.CloseHandle(self.handle)
                self.handle = None
            self.kernel.LocalFree(self.descriptor)

    def close(self):
        self.running=False
        # 唤醒仅监听中的线程，避免跨线程关闭后产生句柄复用/二次关闭。
        if self.ready and self.api.WaitNamedPipeW(self.name,100):
            wake=self.api.CreateFileW(self.name,0xC0000000,0,None,3,0,None)
            if _valid_handle(wake): self.api.CloseHandle(wake)
        self.thread.join(timeout=.2)

    def acl_is_private(self):
        return self.private_acl

    def _read_private_acl(self):
        from platform_runtime import current_user_sid
        self.adv.GetKernelObjectSecurity.argtypes=[wt.HANDLE,wt.DWORD,ctypes.c_void_p,wt.DWORD,ctypes.POINTER(wt.DWORD)]
        self.adv.GetKernelObjectSecurity.restype=wt.BOOL
        size=wt.DWORD()
        self.adv.GetKernelObjectSecurity(self.handle,4,None,0,ctypes.byref(size))
        buf=ctypes.create_string_buffer(size.value)
        if not self.adv.GetKernelObjectSecurity(self.handle,4,buf,size,ctypes.byref(size)): return False
        # Read canonical SIDs and masks; Windows may serialize the same ACE as an alias or hex rights.
        # https://learn.microsoft.com/en-us/windows/win32/ipc/named-pipe-security-and-access-rights
        control, revision = wt.WORD(), wt.DWORD()
        if not self.adv.GetSecurityDescriptorControl(buf, ctypes.byref(control), ctypes.byref(revision)):
            return False
        present, defaulted, acl = wt.BOOL(), wt.BOOL(), ctypes.c_void_p()
        if not self.adv.GetSecurityDescriptorDacl(buf, ctypes.byref(present), ctypes.byref(acl), ctypes.byref(defaulted)):
            return False
        if not present.value or not acl.value:
            return False

        class AclSize(ctypes.Structure):
            _fields_ = [('count', wt.DWORD), ('used', wt.DWORD), ('free', wt.DWORD)]

        class AllowedAce(ctypes.Structure):
            _fields_ = [('type', wt.BYTE), ('flags', wt.BYTE), ('size', wt.WORD),
                        ('mask', wt.DWORD), ('sid_start', wt.DWORD)]

        info = AclSize()
        if not self.adv.GetAclInformation(acl, ctypes.byref(info), ctypes.sizeof(info), 2) or info.count != 3:
            return False
        entries = []
        for index in range(info.count):
            pointer = ctypes.c_void_p()
            if not self.adv.GetAce(acl, index, ctypes.byref(pointer)):
                return False
            ace = ctypes.cast(pointer, ctypes.POINTER(AllowedAce)).contents
            if ace.type != 0 or ace.size < 20:
                return False
            sid = wt.LPWSTR()
            if not self.adv.ConvertSidToStringSidW(ctypes.c_void_p(pointer.value + AllowedAce.sid_start.offset), ctypes.byref(sid)):
                return False
            try:
                entries.append((ace.type, ace.flags, ace.mask, sid.value))
            finally:
                self.kernel.LocalFree(sid)
        return private_pipe_acl_matches(control.value, entries, current_user_sid())


def private_pipe_acl_matches(control, entries, user_sid):
    expected = {user_sid, 'S-1-5-18', 'S-1-5-32-544'}
    return (bool(control & 0x1000) and len(entries) == 3 and len(expected) == 3
            and {row[3] for row in entries} == expected
            and all(kind == 0 and flags == 0 and mask in {0x10000000, 0x1f01ff}
                    for kind, flags, mask, sid in entries))
