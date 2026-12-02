"""已绑定浏览器的内存认证通道；不读取密码库、不自动换连接。"""
from windows_edge_bridge import status


def mac_mode():
    from finance_backend import mac_native_enabled
    return mac_native_enabled()


def bridge_status():
    if mac_mode():
        from finance_backend import mac_target
        from mac_edge_bridge import _target
        # Bind the existing explicit namespace/window; do not discover a fallback.
        binding=mac_target()
        current,_=_target('0',**binding)
        return current
    return status()


def transport_ready(bridge):
    return bool(bridge.get('ready') and not bridge.get('synthetic_profile') and
                (bridge.get('auth_socket_path') if mac_mode() else bridge.get('auth_pipe_name')) and
                bridge.get('auth_transport_alive') and bridge.get('auth_pipe_acl_verified'))


def memory_call(bridge,packet):
    if mac_mode():
        from mac_auth_socket import call
        return call(bridge['auth_socket_path'],bridge['host_pid'],packet)
    from windows_auth_pipe import call
    return call(bridge['auth_pipe_name'],bridge['host_pid'],packet)
