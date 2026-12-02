
import os, sys
_root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))
if _root_dir not in sys.path:
    sys.path.insert(0, _root_dir)

from .send_coupon import send_hk_coupon
