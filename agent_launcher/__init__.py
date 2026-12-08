"""agent-launcher: spawn, track, and cooperatively steer named CLI agent
processes across supported providers.

Extracted from BACH's Agent Launcher (system/hub/agent_launcher.py),
generalized to be usable outside BACH: no dependency on BACH's SQLite
schema (bach_agents/bach_experts), agent-folder scanning convention
(agents/_experts/*/SKILL.md), or BaseHandler/i18n glue. See README.md for
scope and provenance.
"""

from .registry import AgentProcessRegistry, AgentRecord
from .launcher import AgentLauncher, StartResult
from .control import OperatorControl
from .doctor import run_doctor, DoctorReport
from .process import spawn_named_process
from .providers import (
    INSTRUCTION_FILES,
    PROVIDERS,
    ProviderError,
    ProviderPlan,
    build_provider_plan,
    find_provider_cli,
    instruction_filename,
)

__version__ = "0.2.0"

__all__ = [
    "AgentProcessRegistry",
    "AgentRecord",
    "AgentLauncher",
    "StartResult",
    "OperatorControl",
    "run_doctor",
    "DoctorReport",
    "spawn_named_process",
    "INSTRUCTION_FILES",
    "PROVIDERS",
    "ProviderError",
    "ProviderPlan",
    "build_provider_plan",
    "find_provider_cli",
    "instruction_filename",
    "__version__",
]
