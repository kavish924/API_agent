"""A poll with the strongest release gate the configuration allows (spec 01 F1.7).

Kept apart from `pipeline.poll` because the gates themselves import the pipeline.
"""

from __future__ import annotations

from guardian import pipeline
from guardian.apidiff.gate import make_diff_assessor
from guardian.common.context import AppContext
from guardian.extract.extractor import llm_available
from guardian.extract.gate import make_release_assessor
from guardian.pipeline.types import GATE_API_DIFF_ONLY, GATE_APPLIED, PollResult


def gated_poll(ctx: AppContext) -> PollResult:
    if llm_available(ctx.llm):
        # The full gate: release notes (extraction) and the API diff together.
        return pipeline.poll(ctx, assessor=make_release_assessor(ctx), gate_label=GATE_APPLIED)
    # No model configured: the gate can only look at the code.
    return pipeline.poll(ctx, assessor=make_diff_assessor(ctx), gate_label=GATE_API_DIFF_ONLY)
