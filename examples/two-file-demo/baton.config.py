"""BatonOrch 2-File Demo Configuration (File 1 of 2)."""

from __future__ import annotations

import sys

from baton_orch import Config, connect, env

config = Config(
    name="order-delivery-pos-demo",
    profile=["./profiles/dev.env", "./profiles/dev.env.example"],
    locks={"demo_driver_1": 1},
    apps={
        "web_admin": connect(
            "./apps",
            framework="custom",
            command=[sys.executable, "web_admin.py"],
            env={
                "BASE_URL": env("ERP_BASE_URL"),
                "DB_*": env.prefix("ERP_DB_"),
            },
            block_prod=["ERP_DB_NAME"],
        ),
        "mobile_driver": connect(
            "./apps",
            framework="custom",
            command=[sys.executable, "mobile_driver.py"],
            env={
                "TEST_DRIVER_USERNAME": env("DRIVER_USERNAME"),
                "TEST_DRIVER_PASSWORD": env("DRIVER_PASSWORD", secret=True),
                "DB_*": env.prefix("ERP_DB_"),
            },
            block_prod=["ERP_DB_NAME"],
        ),
        "store_pos": connect(
            "./apps",
            framework="custom",
            command=[sys.executable, "store_pos.py"],
            env={
                "BASE_URL": env("POS_BASE_URL"),
                "DB_*": env.prefix("POS_DB_"),
            },
            block_prod=["POS_DB_NAME"],
        ),
    },
)
