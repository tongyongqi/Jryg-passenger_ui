"""按真实Android首页XML结构构造底部三个Tab的离线fixture。"""

import xml.etree.ElementTree as ET

from passenger_android_core import JRYG_android_ui_elements as E
from passenger_android_core.JRYG_android_ui import normalized_tree


PREFIX = E.PASSENGER_BUNDLE_ID + ":id/"


def add_home_tabs(root):
    def node(parent, resource, bounds, text="", clickable=False):
        return ET.SubElement(parent, "android.widget.RelativeLayout", {
            "resource-id": PREFIX + resource if resource else "", "text": text,
            "bounds": bounds, "displayed": "true", "enabled": "true",
            "clickable": str(clickable).lower(), "selected": "false",
        })

    screen = node(root, "", "[0,0][1200,2800]")
    bar = node(screen, "home_tab_bar", "[0,2500][1200,2700]")
    for index, label in enumerate((None, "優惠券", "我的")):
        left = index * 400
        bounds = f"[{left},2500][{left + 400},2700]"
        tab = node(bar, "", bounds, clickable=True)
        node(tab, "item_tab_icon_layout", bounds)
        if label is None:
            node(tab, "lottie_view_home", f"[{left + 100},2520][{left + 250},2670]")
        else:
            node(tab, "txt_name", f"[{left},2600][{left + 400},2700]", label)
    return bar


def home_native():
    root = ET.Element("hierarchy")
    add_home_tabs(root)
    return root


def home_normalized():
    return normalized_tree(ET.tostring(home_native(), encoding="unicode"), E.PASSENGER_BUNDLE_ID)
