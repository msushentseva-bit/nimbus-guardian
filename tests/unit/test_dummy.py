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
"""Unit tests for Milestone 1 coordinator and specialist wiring."""

from google.adk.tools import AgentTool

from app.agent import app, root_agent
from app.config import COORDINATOR_MODEL, SPECIALIST_MODEL
from app.sub_agents.offers_agent import offers_agent
from app.sub_agents.support_agent import support_agent


def test_coordinator_and_specialist_wiring() -> None:
    """Coordinator uses Pro model, holds only AgentTool handles, and exports App."""
    assert app.name == "app"
    assert app.root_agent is root_agent
    assert root_agent.name == "nimbus_guardian"
    assert root_agent.model.model == COORDINATOR_MODEL
    assert support_agent.name == "support_agent"
    assert support_agent.model.model == SPECIALIST_MODEL
    assert offers_agent.name == "offers_agent"
    assert offers_agent.model.model == SPECIALIST_MODEL

    # Coordinator holds zero direct domain/read/write function tools (only 2 AgentTool handles)
    assert len(root_agent.tools) == 2
    assert all(isinstance(t, AgentTool) for t in root_agent.tools)
    delegated_agents = [t.agent for t in root_agent.tools]
    assert delegated_agents == [support_agent, offers_agent]
