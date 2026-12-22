# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Root coordinator agent and ADK ``App`` entrypoint for Nimbus Connect Guardian."""

from __future__ import annotations

from google.adk.agents import Agent
from google.adk.apps import App
from google.adk.models import Gemini
from google.adk.tools import AgentTool
from google.genai import types

from app.config import (
    COORDINATOR_MAX_OUTPUT_TOKENS,
    COORDINATOR_MODEL,
    THINKING_LEVEL,
)
from app.instructions.coordinator import COORDINATOR_INSTRUCTION
from app.observability.logging_config import ObservabilityPlugin
from app.plugins.compaction import build_events_compaction_config
from app.plugins.greeting_guard import greeting_guard_before_model
from app.plugins.self_eval import self_eval_after_model
from app.plugins.service_state_gate import service_state_gate_before_tool
from app.sub_agents.offers_agent import offers_agent
from app.sub_agents.support_agent import support_agent

root_agent = Agent(
    # Keep in sync with create_params.root_agent_name in agents-cli-manifest.yaml:
    # telemetry reports this name as gen_ai.agent.name, and agents-cli reports the
    # manifest's value.
    name="nimbus_guardian",
    description="Nimbus Connect Guardian residential broadband support coordinator.",
    model=Gemini(
        model=COORDINATOR_MODEL,
        retry_options=types.HttpRetryOptions(attempts=3),
    ),
    generate_content_config=types.GenerateContentConfig(
        max_output_tokens=COORDINATOR_MAX_OUTPUT_TOKENS,
        thinking_config=types.ThinkingConfig(
            thinking_level=THINKING_LEVEL,  # type: ignore[arg-type]
            include_thoughts=False,
        ),
    ),
    instruction=COORDINATOR_INSTRUCTION,
    tools=[AgentTool(agent=support_agent), AgentTool(agent=offers_agent)],
    before_model_callback=greeting_guard_before_model,
    before_tool_callback=service_state_gate_before_tool,
    after_model_callback=self_eval_after_model,
)

app = App(
    root_agent=root_agent,
    name="app",
    events_compaction_config=build_events_compaction_config(),
    plugins=[ObservabilityPlugin()],
)
