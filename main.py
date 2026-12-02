# -*- coding: utf-8 -*-
"""
JRYG 自动化工具集 — 统一调度入口

功能菜单:
  1. 创建优惠券 (大陆)       7. 香港发券
  2. 领券活动 (大陆)         8. 香港司机注册审核
  3. 大陆发券               9. 接口退款 (大陆)
  4. 工单创建 (大陆)        10. 数据库控制台
  5. 工单受理 (大陆)        11. 社群抽奖 (大陆)
  6. 工单结算 (大陆)        12. 接口测试 (大陆)
"""
import os
import sys

# 确保项目根目录在 sys.path
_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)


def main():
    print("=" * 60)
    print("  JRYG 自动化工具集 — 统一调度入口")
    print("=" * 60)
    print()
    print("  🇨🇳 大陆工具:")
    print("    1.  创建优惠券 (接口直连)")
    print("    2.  领券活动创建")
    print("    3.  发券 (直连接口)")
    print("    4.  工单创建")
    print("    5.  工单受理")
    print("    6.  工单结算退款")
    print("    7.  接口退款")
    print("    8.  社群抽奖")
    print("    9.  接口自动化测试")
    print("    10. 环境部署 (Jenkins)")
    print("    11. 数据库控制台")
    print()
    print("  🇭🇰 香港工具:")
    print("    12. 创建优惠券 (接口直连)")
    print("    13. 发券")
    print("    14. 司机注册审核")
    print("    15. 环境部署 (Jenkins)")
    print()
    print("  0. 退出")
    print()

    choice = input("请选择功能 (输入数字): ").strip()

    if choice == "1":
        from cn.create_coupon.create_coupon_direct import create_coupon_direct
        create_coupon_direct()
    elif choice == "2":
        from cn.create_coupon_activity.create_coupon_activity import main as activity_main
        activity_main()
    elif choice == "3":
        from cn.send_coupon.send_coupon_direct import send_coupon_direct
        send_coupon_direct()
    elif choice == "4":
        from cn.work_order.order import run_create_flow
        run_create_flow()
    elif choice == "5":
        from cn.work_order.accept_order import run_accept_flow
        run_accept_flow()
    elif choice == "6":
        from cn.work_order.settle_order import run_settle_flow
        run_settle_flow()
    elif choice == "7":
        from cn.refund_order.refund_order import apply_refund
        apply_refund()
    elif choice == "8":
        from cn.community_draw.community_draw import main as draw_main
        draw_main()
    elif choice == "9":
        from cn.api_test.main import run as run_test
        run_test()
    elif choice == "10":
        from cn.deploy.deploy import main as deploy_main
        deploy_main()
    elif choice == "11":
        from shared.database.mysql_client import run_interactive_console
        run_interactive_console()
    elif choice == "12":
        from hk.create_coupon.create_coupon import create_coupon
        create_coupon()
    elif choice == "13":
        from hk.send_coupon.send_coupon import send_hk_coupon
        mobile = input("请输入手机号: ").strip()
        send_hk_coupon(mobile)
    elif choice == "14":
        from hk.driver_register.dcms_recruit_audit import main as audit_main
        audit_main()
    elif choice == "15":
        from hk.deploy.deploy import main as hk_deploy_main
        hk_deploy_main()
    elif choice == "0":
        print("再见！")
    else:
        print(f"无效选择: {choice}")


if __name__ == "__main__":
    main()
