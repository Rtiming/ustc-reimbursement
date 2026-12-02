"""Mac原生桥按本次盘点绑定：从当前inventory取命名空间，按请求的tab_id定位窗口。

只读盘点，不开页、不切标签。请求没给tab_id时，只在恰有一个财务标签时采用它；
其余情况停止并说明，不猜第一个。与手写--tab-namespace/--window-id等价，只是省去抄写。
"""
import re


def request_tab_id(request):
    """从标准JSON请求中取tab_id：enqueue的parameters或直接方法的params。"""
    params = request.get('params') if isinstance(request, dict) else None
    if not isinstance(params, dict):
        return None
    for holder in (params.get('parameters'), params):
        if isinstance(holder, dict) and holder.get('tab_id') is not None:
            value = str(holder['tab_id'])
            if not re.fullmatch(r'[0-9]+', value):
                raise ValueError('请求的tab_id须是本次盘点的数字标签')
            return value
    return None


def binding_from_inventory(value, tab_id=None):
    namespace = value.get('tab_id_namespace') if isinstance(value, dict) else None
    if value.get('backend') != 'edge_native_messaging' or not isinstance(namespace, str) or not namespace.startswith('edge-native-messaging:'):
        raise ValueError('当前盘点不是原生桥结果；--bind-live只用于Mac原生桥')
    tabs = [t for t in value.get('tabs', []) if isinstance(t, dict)]
    if tab_id is None:
        finance = [t for t in value.get('session_tabs', tabs) if isinstance(t, dict) and t.get('finance_scope', True)]
        if len(finance) != 1:
            raise ValueError(f'请求没给tab_id，且当前有{len(finance)}个财务标签；请在请求里写明tab_id')
        tab = finance[0]
    else:
        if tab_id not in value.get('all_tab_ids', []):
            raise ValueError('请求的tab_id不在本次盘点中；标签可能已关闭或属于旧连接，请重新开页')
        matches = [t for t in tabs if t.get('tab_id') == tab_id]
        if len(matches) != 1:
            raise ValueError('请求的tab_id不是本次盘点的财务标签')
        tab = matches[0]
    window = str(tab.get('window_id', ''))
    if not re.fullmatch(r'[0-9]+', window):
        raise ValueError('盘点缺少该标签的窗口ID')
    return {'backend': 'edge_native_messaging', 'tab_namespace': namespace, 'window_id': window,
            'tab_id': str(tab['tab_id']), 'epoch': value.get('epoch')}


def live_binding(request, inventory=None):
    if inventory is None:
        from mac_edge_bridge import inventory as read_inventory
        inventory = read_inventory()
    return binding_from_inventory(inventory, request_tab_id(request))
