"""Framework-agnostic Skill lifecycle management for AI agents.

`SkillManager` validates, stores, discovers, governs and composes Skills; it
never runs an agent. Every extension point is an abstract base class, every
collaborator is injected fully built through one `SkillManagerSetup`, and every
operation takes one validated request object.
"""

from importlib.metadata import version

from skill_manager.api import SkillManager
from skill_manager.config import SkillManagerConfig, SkillManagerSetup
from skill_manager.discovery import (
    DEFAULT_SCOPE,
    DiscoveryProvider,
    RetrievalLoomDiscoveryConfig,
    RetrievalLoomDiscoveryProvider,
    skill_document,
)
from skill_manager.errors import (
    CapabilityResolutionError,
    OptionalDependencyError,
    SkillApprovalError,
    SkillBundleError,
    SkillConflictError,
    SkillCreationDisabledError,
    SkillDependencyCycleError,
    SkillDependencyError,
    SkillDiscoveryError,
    SkillGenerationError,
    SkillGovernanceError,
    SkillLifecycleError,
    SkillManagerClosedError,
    SkillManagerError,
    SkillNotFoundError,
    SkillRejectionError,
    SkillRollbackError,
    SkillSourceError,
    SkillValidationError,
)
from skill_manager.generation import SkillFeedback, SkillGenerationRequest, SkillGenerator
from skill_manager.models import (
    Skill,
    SkillBundle,
    SkillCapability,
    SkillDependency,
    SkillGovernance,
    SkillLifecycle,
    SkillLifecycleState,
    SkillMetadata,
    SkillOrigin,
    SkillProvenance,
    SkillReference,
)
from skill_manager.observability import (
    NoOpSkillObservabilitySink,
    SkillObservabilityEvent,
    SkillObservabilitySink,
    SkillObservabilityValue,
)
from skill_manager.registry import InMemorySkillRegistry, SkillRegistry
from skill_manager.requests import (
    ApproveSkillRequest,
    BuildBundleRequest,
    DiscoverSkillsRequest,
    GenerateSkillRequest,
    IndexSkillsRequest,
    LifecycleTransition,
    LoadSkillRequest,
    RegisterSkillRequest,
    RejectSkillRequest,
    RemoveSkillRequest,
    ResolveDependenciesRequest,
    ScheduleRefreshRequest,
    SkillDiscoveryFilters,
    SkillLookup,
    SkillQuery,
    SkillRef,
    SkillYamlDocument,
)
from skill_manager.resolution import resolve_dependencies
from skill_manager.sources import (
    FilesystemSkillSource,
    FilesystemSkillSourceConfig,
    SkillSource,
    SkillSourceSnapshot,
)
from skill_manager.validation import (
    SkillValidator,
    dump_skill_yaml,
    parse_skill_yaml,
)

__version__ = version("agskillmanager")

__all__ = [
    "DEFAULT_SCOPE",
    "ApproveSkillRequest",
    "BuildBundleRequest",
    "CapabilityResolutionError",
    "DiscoverSkillsRequest",
    "DiscoveryProvider",
    "FilesystemSkillSource",
    "FilesystemSkillSourceConfig",
    "GenerateSkillRequest",
    "InMemorySkillRegistry",
    "IndexSkillsRequest",
    "LifecycleTransition",
    "LoadSkillRequest",
    "NoOpSkillObservabilitySink",
    "OptionalDependencyError",
    "RegisterSkillRequest",
    "RejectSkillRequest",
    "RemoveSkillRequest",
    "ResolveDependenciesRequest",
    "RetrievalLoomDiscoveryConfig",
    "RetrievalLoomDiscoveryProvider",
    "ScheduleRefreshRequest",
    "Skill",
    "SkillApprovalError",
    "SkillBundle",
    "SkillBundleError",
    "SkillCapability",
    "SkillConflictError",
    "SkillCreationDisabledError",
    "SkillDependency",
    "SkillDependencyCycleError",
    "SkillDependencyError",
    "SkillDiscoveryError",
    "SkillDiscoveryFilters",
    "SkillFeedback",
    "SkillGenerationError",
    "SkillGenerationRequest",
    "SkillGenerator",
    "SkillGovernance",
    "SkillGovernanceError",
    "SkillLifecycle",
    "SkillLifecycleError",
    "SkillLifecycleState",
    "SkillLookup",
    "SkillManager",
    "SkillManagerClosedError",
    "SkillManagerConfig",
    "SkillManagerError",
    "SkillManagerSetup",
    "SkillMetadata",
    "SkillNotFoundError",
    "SkillObservabilityEvent",
    "SkillObservabilitySink",
    "SkillObservabilityValue",
    "SkillOrigin",
    "SkillProvenance",
    "SkillQuery",
    "SkillRef",
    "SkillReference",
    "SkillRegistry",
    "SkillRejectionError",
    "SkillRollbackError",
    "SkillSource",
    "SkillSourceError",
    "SkillSourceSnapshot",
    "SkillValidationError",
    "SkillValidator",
    "SkillYamlDocument",
    "__version__",
    "dump_skill_yaml",
    "parse_skill_yaml",
    "resolve_dependencies",
    "skill_document",
]
