"""agent-launcher: spawn, track, and cooperatively steer named CLI agent
processes across supported providers.

Extracted from BACH's Agent Launcher (system/hub/agent_launcher.py),
generalized to be usable outside BACH: no dependency on BACH's SQLite
schema (bach_agents/bach_experts), agent-folder scanning convention
(agents/_experts/*/SKILL.md), or BaseHandler/i18n glue. See README.md for
scope and provenance.
"""

from .control import OperatorControl
from .doctor import DoctorReport, run_doctor
from .launcher import (
    AgentLauncher,
    ProviderCompletionReceipt,
    ProviderCompletionUnavailable,
    ProviderStartReceipt,
    StartResult,
)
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
from .registry import AgentProcessRegistry, AgentRecord

__version__ = "0.2.0"

__all__ = [
    "INSTRUCTION_FILES",
    "PROVIDERS",
    "AgentLauncher",
    "AgentProcessRegistry",
    "AgentRecord",
    "DoctorReport",
    "OperatorControl",
    "ProviderCompletionReceipt",
    "ProviderCompletionUnavailable",
    "ProviderError",
    "ProviderPlan",
    "ProviderStartReceipt",
    "StartResult",
    "__version__",
    "build_provider_plan",
    "find_provider_cli",
    "instruction_filename",
    "run_doctor",
    "spawn_named_process",
]
