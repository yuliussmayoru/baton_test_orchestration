---
trigger: always_on
---

# Living Documentation & Governance Sync Standard

To keep architectural agreements permanent and prevent drift across sessions:

1. **Whenever a new standard, decision, or framework rule is agreed upon**:
   - Update the matching rule file in `.agents/rules/` (keep every file under **24,000 bytes**).
   - Update the corresponding runbook in `.agents/skills/*/SKILL.md` if workflow steps changed.
   - Update the matching reference document in `docs/01..04*.md`.
2. **Whenever changing CLI flags, adapter schema fields, SDK methods, or `FaultClass` values**:
   - Update `docs/02-PROTOCOL-AND-CONTRACTS.md` and `README.md`.
   - Keep built-in Python (`src/baton_orch/sdk/client.py`), TypeScript (`sdks/typescript/index.ts`), and Groovy (`sdks/groovy/OrchClient.groovy`) SDKs at feature parity.
3. **Rule & Skill Hygiene**:
   - `AGENTS.md` stays concise as the entry point and index.
   - Every `.agents/skills/<name>/SKILL.md` MUST include valid YAML frontmatter with `name` and `description`.
   - Never commit real credentials or `.env` files (use `.env.example` placeholders only).
4. **Katalon Studio Status Tracking**:
   - Until a live Katalon Studio project + `katalonc` KRE license are available, clearly mark Katalon templates and docs as *"contract-first template (unverified on KRE)"*. Remove that notice only after a live `katalonc` run passes.
