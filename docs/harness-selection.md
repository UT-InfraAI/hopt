# Harness selection (2026-11-10)

This is the selection snapshot from 2026-11-10. The counts and eligibility judgments below describe that survey. See [harnesses.json](../harnesses.json) for the named scan targets in this checkout.

## Criteria

1. The project itself runs a multi-turn LLM loop (research session judgment).
2. Metrics were retrievable from the GitHub API.
3. Not archived.
4. Not a fork.
5. Primary GitHub language is one of Python, TypeScript, Rust.
6. Pushed within 183 days.
7. At least one merged pull request within 90 days (accepts contributions).
8. Large tier: top 30 by GitHub stars among eligible projects.
9. Mid tier: top 30 by GitHub stars among the remaining eligible projects with 1,000-30,000 stars.

## Selected (60)

| # | Tier | Repository | Language | Stars | Merged PRs (90d) | Case source |
|---|---|---|---|---|---|---|
| 1 | large | openclaw/openclaw | TypeScript | 394308 | 46724 | yes |
| 2 | large | NousResearch/hermes-agent | Python | 262491 | 11199 | yes |
| 3 | large | anomalyco/opencode | TypeScript | 225930 | 5089 | yes |
| 4 | large | Significant-Gravitas/AutoGPT | Python | 187986 | 1579 |  |
| 5 | large | langchain-ai/langchain | Python | 149335 | 599 | yes |
| 6 | large | openai/codex | Rust | 134793 | 4265 | yes |
| 7 | large | earendil-works/pi | TypeScript | 121282 | 386 |  |
| 8 | large | browser-use/browser-use | Python | 120631 | 121 |  |
| 9 | large | google-gemini/gemini-cli | TypeScript | 108764 | 255 |  |
| 10 | large | zed-industries/zed | Rust | 94700 | 1463 |  |
| 11 | large | bytedance/deer-flow | Python | 85230 | 1803 |  |
| 12 | large | cline/cline | TypeScript | 71515 | 766 | yes |
| 13 | large | openinterpreter/openinterpreter | Rust | 68855 | 48 |  |
| 14 | large | microsoft/autogen | Python | 61777 | 2 |  |
| 15 | large | crewAIInc/crewAI | Python | 60746 | 447 |  |
| 16 | large | FoundationAgents/OpenManus | Python | 58947 | 1 |  |
| 17 | large | zylon-ai/private-gpt | Python | 57634 | 55 | yes |
| 18 | large | aaif-goose/goose | Rust | 56440 | 631 |  |
| 19 | large | run-llama/llama_index | Python | 52868 | 77 |  |
| 20 | large | HKUDS/nanobot | Python | 50000 | 750 | yes |
| 21 | large | langchain-ai/langgraph | Python | 44771 | 245 |  |
| 22 | large | agno-agi/agno | Python | 43140 | 589 |  |
| 23 | large | agentscope-ai/agentscope | Python | 35759 | 467 |  |
| 24 | large | OpenBMB/ChatDev | Python | 34720 | 3 |  |
| 25 | large | langchain-ai/deepagents | Python | 31182 | 1471 |  |
| 26 | large | assafelovic/gpt-researcher | Python | 30623 | 112 |  |
| 27 | large | openai/openai-agents-python | Python | 30602 | 683 |  |
| 28 | large | huggingface/smolagents | Python | 30305 | 7 |  |
| 29 | large | mastra-ai/mastra | TypeScript | 29457 | 4705 |  |
| 30 | large | QwenLM/qwen-code | TypeScript | 29176 | 3895 | yes |
| 31 | mid | vercel/ai | TypeScript | 27859 | 2779 | yes |
| 32 | mid | Fosowl/agenticSeek | Python | 27654 | 11 |  |
| 33 | mid | deepset-ai/haystack | Python | 26985 | 790 |  |
| 34 | mid | browserbase/stagehand | TypeScript | 25994 | 308 |  |
| 35 | mid | Skyvern-AI/skyvern | Python | 23376 | 966 |  |
| 36 | mid | google/adk-python | Python | 22177 | 50 |  |
| 37 | mid | 1jehuang/jcode | Rust | 21685 | 150 |  |
| 38 | mid | pydantic/pydantic-ai | Python | 21131 | 2405 | yes |
| 39 | mid | elizaOS/eliza | TypeScript | 19838 | 10058 |  |
| 40 | mid | agent0ai/agent-zero | Python | 19824 | 39 |  |
| 41 | mid | langchain-ai/langchainjs | TypeScript | 18340 | 252 |  |
| 42 | mid | emcie-co/parlant | Python | 18331 | 38 |  |
| 43 | mid | rowboatlabs/rowboat | TypeScript | 18152 | 383 |  |
| 44 | mid | camel-ai/camel | Python | 18024 | 13 |  |
| 45 | mid | leon-ai/leon | TypeScript | 17659 | 3 |  |
| 46 | mid | HKUDS/DeepCode | Python | 16837 | 65 |  |
| 47 | mid | eigent-ai/eigent | TypeScript | 15796 | 210 |  |
| 48 | mid | microsoft/RD-Agent | Python | 15323 | 11 |  |
| 49 | mid | microsoft/agent-framework | Python | 14625 | 1180 |  |
| 50 | mid | simular-ai/Agent-S | Python | 12930 | 4 |  |
| 51 | mid | simonw/llm | Python | 12745 | 45 |  |
| 52 | mid | nearai/ironclaw | Rust | 12717 | 221 |  |
| 53 | mid | dataelement/bisheng | Python | 12231 | 306 |  |
| 54 | mid | aden-hive/hive | Python | 11152 | 11 |  |
| 55 | mid | VoltAgent/voltagent | TypeScript | 10944 | 19 |  |
| 56 | mid | mcp-use/mcp-use | TypeScript | 10866 | 360 |  |
| 57 | mid | microsoft/UFO | Python | 10198 | 5 |  |
| 58 | mid | SWE-agent/mini-swe-agent | Python | 9522 | 1 |  |
| 59 | mid | MervinPraison/PraisonAI | Python | 9334 | 1344 |  |
| 60 | mid | strands-agents/harness-sdk | TypeScript | 9157 | 878 |  |

## Excluded (66)

| Repository | Reason |
|---|---|
| MoonshotAI/kimi-cli | archived |
| RooCodeInc/Roo-Code | archived |
| microsoft/TaskWeaver | archived |
| reworkd/AgentGPT | archived |
| 0xPlaygrounds/rig | below top 30 mid by stars |
| AI4Finance-Foundation/FinRobot | below top 30 mid by stars |
| Abraxas-365/langchain-rust | below top 30 mid by stars |
| AgentEra/Agently | below top 30 mid by stars |
| BuilderIO/agent-native | below top 30 mid by stars |
| Eigenwise/atomic-agents | below top 30 mid by stars |
| KunAgent/Kun | below top 30 mid by stars |
| MoonshotAI/kimi-code | below top 30 mid by stars |
| NVIDIA/NeMo-Agent-Toolkit | below top 30 mid by stars |
| OpenHands/software-agent-sdk | below top 30 mid by stars |
| Pinvou/pinvou-agent | below top 30 mid by stars |
| PrefectHQ/marvin | below top 30 mid by stars |
| PurpleDoubleD/locally-uncensored | below top 30 mid by stars |
| VRSEN/agency-swarm | below top 30 mid by stars |
| ag2ai/ag2 | below top 30 mid by stars |
| agentuniverse-ai/agentUniverse | below top 30 mid by stars |
| apache/burr | below top 30 mid by stars |
| ax-llm/ax | below top 30 mid by stars |
| cloudflare/vibesdk | below top 30 mid by stars |
| evalstate/fast-agent | below top 30 mid by stars |
| genkit-ai/genkit | below top 30 mid by stars |
| google/adk-js | below top 30 mid by stars |
| gptme/gptme | below top 30 mid by stars |
| i-am-bee/beeai-framework | below top 30 mid by stars |
| inkeep/agents | below top 30 mid by stars |
| itayinbarr/little-coder | below top 30 mid by stars |
| kyegomez/swarms | below top 30 mid by stars |
| langchain-ai/deepagentsjs | below top 30 mid by stars |
| langchain-ai/langgraphjs | below top 30 mid by stars |
| letta-ai/letta-code | below top 30 mid by stars |
| modelscope/ms-agent | below top 30 mid by stars |
| moltis-org/moltis | below top 30 mid by stars |
| nottelabs/notte | below top 30 mid by stars |
| om-ai-lab/OmAgent | below top 30 mid by stars |
| open-multi-agent/open-multi-agent | below top 30 mid by stars |
| openai/openai-agents-js | below top 30 mid by stars |
| refly-ai/refly | below top 30 mid by stars |
| thClaws/thClaws | below top 30 mid by stars |
| xuzhougeng/wisp-science | below top 30 mid by stars |
| microsoft/semantic-kernel | language C# |
| Core-Mate/OpenGUI | language HTML |
| iflytek/astron-agent | language Java |
| Aider-AI/aider | no merged PR in 90 days |
| GreyDGL/PentestGPT | no merged PR in 90 days |
| Intelligent-Internet/ii-agent | no merged PR in 90 days |
| Josh-XT/AGiXT | no merged PR in 90 days |
| SWE-agent/SWE-agent | no merged PR in 90 days |
| The-Pocket/PocketFlow | no merged PR in 90 days |
| Upsonic/Upsonic | no merged PR in 90 days |
| camel-ai/owl | no merged PR in 90 days |
| cheshire-cat-ai/core | no merged PR in 90 days |
| continuedev/continue | no merged PR in 90 days |
| craft-ai-agents/craft-agents-oss | no merged PR in 90 days |
| google-gemini/computer-use-preview | no merged PR in 90 days |
| julep-ai/julep | no merged PR in 90 days |
| stakpak/agent | no merged PR in 90 days |
| superagent-ai/grok-cli | no merged PR in 90 days |
| virattt/dexter | no merged PR in 90 days |
| FoundationAgents/MetaGPT | no push in 183 days |
| TransformerOptimus/SuperAGI | no push in 183 days |
| Gentleman-Programming/gentle-shell | not a multi-turn agent |
| supercog-ai/agentic | outside mid star range 1000-30000 |
