"""Errors whose message is safe and useful to show to the user."""


class PipelineError(Exception):
    """A pipeline stage failed; str(error) is shown on the Pipeline page."""


class GeminiError(PipelineError):
    """The Gemini API call failed (quota, key, model, invalid output)."""


class ToolServiceError(PipelineError):
    """The Flask tool service is unreachable or returned an error."""
