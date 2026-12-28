# Distributed Multi-Server BatonOrch Example

This example shows how to orchestrate tests deployed across **3 separate servers**:
- **Server A** (`9501`): Playwright A (Web Admin) — authenticated with **HMAC-SHA256**
- **Server B** (`9502`): Appium A (Android Emulator) — authenticated with **HMAC-SHA256**
- **Server C** (`9503`): Playwright B (Store POS) — authenticated with **Bearer Token**
- **Controller** (`9400`): BatonOrch Hub + Engine (`baton.config.py` + `tests/test_cross_server.py`)

## Quick Start

1. On **Server A**, **Server B**, and **Server C**, install BatonOrch and start `orch agent`:
   ```bash
   pip install baton-orch

   # Server A
   export SERVER_A_AGENT_SECRET="replace-with-strong-secret-a"
   orch agent start --config ./agents/server-a/baton-agent.yaml

   # Server B
   export SERVER_B_AGENT_SECRET="replace-with-strong-secret-b"
   orch agent start --config ./agents/server-b/baton-agent.yaml

   # Server C
   export SERVER_C_AGENT_TOKEN="replace-with-strong-token-c"
   orch agent start --config ./agents/server-c/baton-agent.yaml
   ```

2. On the **Controller**, copy `profiles/dev.env.example` to `profiles/dev.env`, set your server URLs & secrets, then run:
   ```bash
   orch doctor ./tests/test_cross_server.py
   orch run ./tests/test_cross_server.py --headed --record-video
   orch ui
   ```
