from typing import Any, Sequence, Type

from heygen.temporal.common.queue import TemporalQueue
from heygen.temporal.worker.config.workflow import WorkflowConfig


class AvatarRealtimeWorkflowConfig(WorkflowConfig):
    """Dedicated workflow worker for AvatarRealtimeWorkflow.

    Carved out of the generic `workflow` queue so streaming sessions get their
    own workflow-worker fleet (cache slots, sticky queue tasks). Inherits the
    platform activity set (lifecycle, ETA, SCIM, video_translate helpers) from
    `WorkflowConfig` since those are required for any workflow worker.
    """

    def queue(self) -> str:
        return TemporalQueue.AVATAR_REALTIME_WORKFLOW_QUEUE.value

    def workflows(self) -> Sequence[Type[Any]]:
        from heygen.temporal.workflow.product.avatar_realtime_workflow import AvatarRealtimeWorkflow

        return [AvatarRealtimeWorkflow]
