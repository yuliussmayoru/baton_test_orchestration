"""Controller `baton.config.py` connecting Playwright A (Server A), Appium A (Server B), and Playwright B (Server C)."""

from baton_orch import Config, auth, connect, env, hub

config = Config(
    name="distributed-multi-server-demo",
    profile=["./profiles/dev.env", "./profiles/dev.env.example"],
    locks={"driver_pool_1": 1},
    hub=hub(
        bind="0.0.0.0:9400",
        advertise_url=env("ORCH_PUBLIC_HUB_URL"),
    ),
    apps={
        # Server A: Playwright A (HMAC-SHA256 replay-protected auth)
        "playwright_a": connect(
            remote=env("SERVER_A_AGENT_URL"),
            app="playwright_a",
            auth=auth.hmac(key_id="orch-ctrl", secret=env("SERVER_A_AGENT_SECRET", secret=True)),
            framework="playwright",
            bdd=True,
            env={
                "BASE_URL": env("APP_A_BASE_URL"),
                "DB_*": env.prefix("APP_A_DB_"),
            },
            block_prod=["APP_A_DB_NAME"],
        ),
        # Server B: Appium A (HMAC-SHA256 auth + remote APK preflight on Server B)
        "appium_a": connect(
            remote=env("SERVER_B_AGENT_URL"),
            app="appium_a",
            auth=auth.hmac(key_id="orch-ctrl", secret=env("SERVER_B_AGENT_SECRET", secret=True)),
            framework="appium",
            env={
                "TEST_DRIVER_USERNAME": env("DRIVER_USERNAME"),
                "TEST_DRIVER_PASSWORD": env("DRIVER_PASSWORD", secret=True),
                "DB_*": env.prefix("APP_A_DB_"),
            },
            block_prod=["APP_A_DB_NAME"],
        ),
        # Server C: Playwright B (Bearer token auth)
        "playwright_b": connect(
            remote=env("SERVER_C_AGENT_URL"),
            app="playwright_b",
            auth=auth.bearer(env("SERVER_C_AGENT_TOKEN", secret=True)),
            framework="playwright",
            bdd=True,
            env={
                "BASE_URL": env("APP_C_BASE_URL"),
                "DB_*": env.prefix("APP_C_DB_"),
            },
            block_prod=["APP_C_DB_NAME"],
        ),
    },
)
