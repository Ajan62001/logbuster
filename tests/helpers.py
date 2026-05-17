from logbuster.schema import Event


def event_to_dict(ev: Event) -> dict:
    """Stable, JSON-able projection of an Event for snapshot comparison."""
    return {
        "line_no": ev.line_no,
        "line_span": list(ev.line_span),
        "tool": ev.tool,
        "tool_version": ev.tool_version,
        "parser_name": ev.parser_name,
        "parser_confidence": ev.parser_confidence,
        "timestamp": ev.timestamp.isoformat() if ev.timestamp else None,
        "severity": ev.severity.value,
        "severity_raw": ev.severity_raw,
        "message_id": ev.message_id,
        "stage": ev.stage,
        "command_context": ev.command_context,
        "body": ev.body,
        "tags": sorted(ev.tags),
        "raw_text": ev.raw_text,
    }
